"""Structured chat, vision and embeddings over the configured provider's HTTP API."""

import base64
import json
import sys
import time
from math import isfinite
from urllib.parse import urlsplit

import anthropic
import httpx

from lostfound.config import Settings
from lostfound.contracts import LLMClient

from .schema import matches_schema

# Every answer the app asks for is a small JSON object; a longer one is a runaway generation.
_MAX_TOKENS = 1024


def _bounded(schema):
    """Copy of a JSON schema the model cannot loop in. Ollama turns the schema into a grammar:
    every property becomes required (null stays allowed), so a 4B model cannot skip the item and
    ramble in another field, and maxLength/maxItems cap any free-text loop."""
    if isinstance(schema, list):
        return [_bounded(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    bounded = {key: _bounded(value) for key, value in schema.items()}
    if bounded.get("type") == "string" and "enum" not in bounded:
        bounded.setdefault("maxLength", 300)
    if bounded.get("type") == "array":
        bounded.setdefault("maxItems", 8)
    if isinstance(bounded.get("properties"), dict):
        bounded["required"] = list(bounded["properties"])
    return bounded

# Claude's structured outputs reject these; matches_schema still checks them on the answer.
_CLAUDE_UNSUPPORTED = {
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "minItems", "maxItems", "pattern",
}


def _claude_schema(schema):
    """Copy of a JSON schema Claude accepts: every object closed with all properties required
    (null stays allowed) and unsupported limits dropped."""
    if isinstance(schema, list):
        return [_claude_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key in ("properties", "$defs") and isinstance(value, dict):
            out[key] = {name: _claude_schema(item) for name, item in value.items()}
        elif key not in _CLAUDE_UNSUPPORTED:
            out[key] = _claude_schema(value)
    if isinstance(out.get("properties"), dict):
        out["required"] = list(out["properties"])
        out["additionalProperties"] = False
    return out


def openai_base(url: str) -> str:
    """API root of an OpenAI-compatible server: a bare host gets /v1, a path such as
    Gemini's https://generativelanguage.googleapis.com/v1beta/openai is kept."""
    url = url.rstrip("/")
    return url if urlsplit(url).path else url + "/v1"


class ModelError(RuntimeError):
    """The model request failed or the output did not satisfy its contract."""


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _mime(image: bytes) -> str:
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


class _HttpLLM:
    def __init__(self, settings: Settings):
        self.embed_model = settings.embed_model
        self._text_model = settings.text_model
        self._vision_model = settings.vision_model
        # Claude has no embeddings API, so with it the embeddings stay on Ollama at LLM_BASE_URL.
        self._ollama = settings.llm_provider != "openai_compatible"
        self._claude = None
        if settings.llm_provider == "anthropic":
            self._claude = anthropic.AsyncAnthropic(api_key=settings.llm_api_key or None, timeout=120)
        self._base_url = settings.llm_base_url.rstrip("/")
        self._reasoning_effort = settings.llm_reasoning_effort
        self._log = settings.llm_log
        self._headers = {}
        if not self._ollama:
            self._base_url = openai_base(self._base_url)
            if settings.llm_api_key:
                self._headers["Authorization"] = f"Bearer {settings.llm_api_key}"

    async def _post(self, path: str, payload: dict) -> dict:
        timeout = httpx.Timeout(120, connect=5, write=30, pool=5)
        async with httpx.AsyncClient(timeout=timeout, headers=self._headers) as client:
            for attempt in range(2):
                try:
                    response = await client.post(self._base_url + path, json=payload)
                    response.raise_for_status()
                    value = response.json()
                    if not isinstance(value, dict):
                        raise ModelError("Expected an object in the model HTTP response")
                    return value
                except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError):
                    if attempt:
                        raise ModelError("Model connection failed after retry") from None
                except httpx.HTTPStatusError as exc:
                    raise ModelError(f"Model HTTP request failed ({exc.response.status_code})") from None
                except (httpx.RequestError, httpx.InvalidURL, ValueError):
                    raise ModelError("Invalid model HTTP response or endpoint") from None
        raise AssertionError("Model request did not complete")

    async def chat_json(self, system: str, user: str, schema: dict) -> dict:
        return await self._chat(self._text_model, system, user, [], schema)

    async def vision_json(self, system: str, user: str, images: list[bytes], schema: dict) -> dict:
        return await self._chat(self._vision_model, system, user, images, schema)

    async def _chat(
        self, model: str, system: str, user: str, images: list[bytes], schema: dict,
    ) -> dict:
        started, content, outcome = time.monotonic(), None, "ok"
        try:
            ask = self._claude_text if self._claude else self._http_text
            content = await ask(model, system, user, images, schema)
            return _parse(content, schema)
        except ModelError as exc:
            outcome = str(exc)
            raise
        finally:
            if self._log:  # LLM_LOG=1: every exchange in `docker compose logs app`, students' words included
                photos = ", ".join(f"{_mime(image)} {len(image) // 1024} KB" for image in images) or "none"
                print(
                    f"=== LLM {model} {schema.get('title', '')} {time.monotonic() - started:.1f}s {outcome}\n"
                    f"SYSTEM: {system}\nUSER: {user}\nPHOTOS: {photos}\nANSWER: {content}\n",
                    file=sys.stderr, flush=True,
                )

    async def _http_text(
        self, model: str, system: str, user: str, images: list[bytes], schema: dict,
    ) -> str | None:
        message = {"role": "user", "content": user}
        payload = {
            "model": model, "stream": False,
            "messages": [{"role": "system", "content": system}, message],
        }
        encoded = [base64.b64encode(image).decode("ascii") for image in images]
        if self._ollama:
            if encoded:
                message["images"] = encoded
            payload.update(format=_bounded(schema), think=False, options={"temperature": 0, "num_predict": _MAX_TOKENS})
            response = await self._post("/api/chat", payload)
        else:
            if encoded:
                message["content"] = [{"type": "text", "text": user}] + [
                    {"type": "image_url", "image_url": {"url": f"data:{_mime(image)};base64,{data}"}}
                    for image, data in zip(images, encoded, strict=True)
                ]
            payload.update(temperature=0, max_tokens=_MAX_TOKENS, response_format={
                "type": "json_schema", "json_schema": {"name": "model_output", "schema": schema},
            })
            if self._reasoning_effort:  # thinking models spend max_tokens and seconds on reasoning
                payload["reasoning_effort"] = self._reasoning_effort
            response = await self._post("/chat/completions", payload)
        try:
            return (response["message"] if self._ollama else response["choices"][0]["message"])["content"]
        except (KeyError, IndexError, TypeError):
            return None

    async def _claude_text(
        self, model: str, system: str, user: str, images: list[bytes], schema: dict,
    ) -> str | None:
        content = [
            {"type": "image", "source": {
                "type": "base64", "media_type": _mime(image), "data": base64.b64encode(image).decode("ascii"),
            }}
            for image in images
        ] + [{"type": "text", "text": user}]
        output_config = {"format": {"type": "json_schema", "schema": _claude_schema(schema)}}
        if self._reasoning_effort:
            output_config["effort"] = self._reasoning_effort
        try:
            response = await self._claude.beta.messages.create(
                model=model, system=system, messages=[{"role": "user", "content": content}],
                max_tokens=8 * _MAX_TOKENS,  # thinking is always on and spends the same budget
                output_config=output_config,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",  # a declined request reruns on another model
            )
        except anthropic.APIStatusError as exc:
            raise ModelError(f"Model HTTP request failed ({exc.status_code})") from None
        except anthropic.APIError:
            raise ModelError("Model connection failed after retry") from None
        return next((block.text for block in response.content if block.type == "text"), None)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        path = "/api/embed" if self._ollama else "/embeddings"
        data = await self._post(path, {"model": self.embed_model, "input": texts})
        try:
            if self._ollama:
                vectors = data["embeddings"]
            else:
                rows = sorted(data["data"], key=lambda row: row.get("index", 0))  # Gemini omits index 0
                if [row.get("index", 0) for row in rows] != list(range(len(texts))):
                    raise ValueError
                vectors = [row["embedding"] for row in rows]
            if not isinstance(vectors, list) or len(vectors) != len(texts):
                raise ValueError
            size = len(vectors[0])
            if not size or any(
                not isinstance(vector, list) or len(vector) != size
                or any(type(x) not in (int, float) or not isfinite(x) for x in vector)
                for vector in vectors
            ):
                raise ValueError
            return [[float(value) for value in vector] for vector in vectors]
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ModelError("Invalid model embeddings") from None


def _parse(content, schema: dict) -> dict:
    try:
        value = json.loads(content, parse_constant=_invalid_constant)
        if isinstance(value, dict) and matches_schema(value, schema, schema):
            return value
    except (ValueError, TypeError, RecursionError):
        pass
    raise ModelError("Model output did not satisfy the JSON schema")


def make_llm(settings: Settings) -> LLMClient:
    return _HttpLLM(settings)


def make_privacy_llm(settings: Settings, llm: LLMClient) -> LLMClient:
    """The model for personal-data checks: the local PRIVACY_MODEL on Ollama when set, else llm."""
    if not settings.privacy_model:
        return llm
    model = settings.privacy_model
    return _HttpLLM(settings.model_copy(update={"llm_provider": "ollama", "text_model": model, "vision_model": model}))
