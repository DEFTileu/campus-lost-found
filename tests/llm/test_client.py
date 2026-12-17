import json

import httpx
import pytest

from lostfound.config import Settings
from lostfound.llm import ModelError, _bounded, make_llm

SCHEMA = {
    "type": "object",
    "properties": {"item": {"type": "string", "minLength": 1}},
    "required": ["item"],
    "additionalProperties": False,
}
BASE = "http://model.test"


@pytest.mark.parametrize("provider,path", [
    ("ollama", "/api/chat"), ("openai_compatible", "/v1/chat/completions"),
])
async def test_chat_and_vision(respx_mock, provider, path):
    ollama = provider == "ollama"
    value = json.dumps({"item": "hat"})
    response = (
        {"message": {"content": value}} if ollama
        else {"choices": [{"message": {"content": value}}]}
    )
    route = respx_mock.post(BASE + path).respond(json=response)
    llm = make_llm(Settings(
        llm_provider=provider, llm_base_url=BASE if ollama else BASE + "/v1/",
        llm_api_key="test-key", text_model="text-test", vision_model="vision-test",
    ))
    assert await llm.chat_json("System", "Text", SCHEMA) == {"item": "hat"}
    assert await llm.vision_json("System", "Photo", [b"\x89PNG\r\n\x1a\n"], SCHEMA) == {
        "item": "hat",
    }
    chat, vision = [json.loads(call.request.content) for call in route.calls]
    assert chat["model"] == "text-test"
    assert vision["model"] == "vision-test"
    assert chat["messages"] == [
        {"role": "system", "content": "System"}, {"role": "user", "content": "Text"},
    ]
    assert vision["stream"] is False
    if ollama:
        assert vision["format"] == _bounded(SCHEMA) and vision["think"] is False
        assert vision["options"]["temperature"] == 0
        assert vision["messages"][1]["images"] == ["iVBORw0KGgo="]
    else:
        assert route.calls.last.request.headers["authorization"] == "Bearer test-key"
        assert vision["response_format"]["type"] == "json_schema"
        assert vision["response_format"]["json_schema"]["schema"] == SCHEMA
        assert vision["messages"][1]["content"][1] == {
            "type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
        }


@pytest.mark.parametrize("provider,path,response", [
    ("ollama", "/api/embed", {"embeddings": [[1.0], [2.0]]}),
    ("openai_compatible", "/v1/embeddings", {
        "data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}],
    }),
    # Gemini leaves out "index": 0
    ("openai_compatible", "/v1/embeddings", {"data": [{"embedding": [1.0]}, {"index": 1, "embedding": [2.0]}]}),
])
async def test_embeddings_in_input_order(respx_mock, provider, path, response):
    route = respx_mock.post(BASE + path).respond(json=response)
    llm = make_llm(Settings(llm_provider=provider, llm_base_url=BASE, embed_model="test-embed"))
    assert await llm.embed([]) == []
    assert await llm.embed(["one", "two"]) == [[1.0], [2.0]]
    assert llm.embed_model == "test-embed"
    assert json.loads(route.calls.last.request.content) == {
        "model": "test-embed", "input": ["one", "two"],
    }


@pytest.mark.parametrize("content", ["{oops", '{"item": 1}', '{"item": ""}', "{}", "[]"])
async def test_invalid_output_is_not_retried(respx_mock, content):
    route = respx_mock.post(BASE + "/api/chat").respond(json={"message": {"content": content}})
    with pytest.raises(ModelError):
        await make_llm(Settings(llm_base_url=BASE)).chat_json("system", "data", SCHEMA)
    assert route.call_count == 1


@pytest.mark.parametrize("recovers", [True, False])
async def test_network_retry_once(respx_mock, recovers):
    response = httpx.Response(200, json={"message": {"content": '{"item":"hat"}'}})
    route = respx_mock.post(BASE + "/api/chat")
    route.side_effect = [httpx.ConnectError("offline"),
                         response if recovers else httpx.ReadTimeout("timeout")]
    llm = make_llm(Settings(llm_base_url=BASE))
    if recovers:
        assert await llm.chat_json("system", "data", SCHEMA) == {"item": "hat"}
    else:
        with pytest.raises(ModelError):
            await llm.chat_json("system", "data", SCHEMA)
    assert route.call_count == 2


def test_bounded_schema_caps_free_text_and_lists():
    from lostfound.llm import _bounded

    schema = {"type": "object", "properties": {
        "place": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "kind": {"type": "string", "enum": ["lost", "found"]},
        "colors": {"type": "array", "items": {"type": "string"}},
        "short": {"type": "string", "maxLength": 20},
    }}
    out = _bounded(schema)["properties"]
    assert out["place"]["anyOf"][0]["maxLength"] == 300
    assert "maxLength" not in out["kind"]
    assert out["colors"]["maxItems"] == 8 and out["colors"]["items"]["maxLength"] == 300
    assert out["short"]["maxLength"] == 20
    assert _bounded(schema)["required"] == ["place", "kind", "colors", "short"]
    assert "maxLength" not in schema["properties"]["place"]["anyOf"][0]  # input not mutated


async def test_gemini_openai_endpoint_keeps_its_path_and_sends_reasoning_effort(respx_mock):
    gemini = "https://generativelanguage.googleapis.com/v1beta/openai"
    route = respx_mock.post(f"{gemini}/chat/completions").respond(
        json={"choices": [{"message": {"content": json.dumps({"item": "hat"})}}]},
    )
    llm = make_llm(Settings(
        llm_provider="openai_compatible", llm_base_url=gemini + "/", llm_api_key="test-key",
        llm_reasoning_effort="low",
    ))
    assert await llm.chat_json("System", "Text", SCHEMA) == {"item": "hat"}
    assert json.loads(route.calls.last.request.content)["reasoning_effort"] == "low"
