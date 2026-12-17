"""Structured chat, vision and embeddings over the configured provider's HTTP API."""

import base64
import json
from math import isfinite
from urllib.parse import urlsplit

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

def openai_base(url: str) -> str:
    """API root of an OpenAI-compatible server: a bare host gets /v1, a path such as
    Gemini's https://generativelanguage.googleapis.com/v1beta/openai is kept."""
    url = url.rstrip("/")
    return url if urlsplit(url).path else url + "/v1"


class ModelError(RuntimeError):
    """The model request failed or the output did not satisfy its contract."""


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _data_uri(image: bytes, encoded: str) -> str:
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "png"
    elif image.startswith((b"GIF87a", b"GIF89a")):
        mime = "gif"
    elif image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        mime = "webp"
    else:
        mime = "jpeg"
    return f"data:image/{mime};base64,{encoded}"


class _HttpLLM:
    def __init__(self, settings: Settings):
        self.embed_model = settings.embed_model
        self._text_model = settings.text_model
        self._vision_model = settings.vision_model
        self._ollama = settings.llm_provider == "ollama"
        self._base_url = settings.llm_base_url.rstrip("/")
        self._reasoning_effort = settings.llm_reasoning_effort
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
                    {"type": "image_url", "image_url": {"url": _data_uri(image, data)}}
                    for image, data in zip(images, encoded, strict=True)
                ]
            payload.update(temperature=0, max_tokens=_MAX_TOKENS, response_format={
                "type": "json_schema", "json_schema": {"name": "model_output", "schema": schema},
            })
            if self._reasoning_effort:  # thinking models spend max_tokens and seconds on reasoning
                payload["reasoning_effort"] = self._reasoning_effort
            response = await self._post("/chat/completions", payload)
        try:
            message = response["message"] if self._ollama else response["choices"][0]["message"]
            value = json.loads(message["content"], parse_constant=_invalid_constant)
            if isinstance(value, dict) and matches_schema(value, schema, schema):
                return value
        except (KeyError, IndexError, ValueError, TypeError, RecursionError):
            pass
        raise ModelError("Model output did not satisfy the JSON schema")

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


def make_llm(settings: Settings) -> LLMClient:
    return _HttpLLM(settings)
