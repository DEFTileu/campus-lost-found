import json

import pytest


class FakeLLM:
    embed_model = "test-model"

    def __init__(self):
        self.calls = []
        self.embedded = []
        self.fail_for = None

    async def embed(self, texts):
        self.embedded.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    async def chat_json(self, system, user, schema):
        if schema["title"] == "TextPrivacy":
            return {"personal_data": getattr(self, "text_private", False)}
        raise AssertionError("The judge should call vision_json.")

    async def vision_json(self, system, user, images, schema):
        if user == "Describe the pictured item.":
            return {"description_en": "red bottle"}
        pair = json.loads(user)
        self.calls.append((pair, images))
        if pair["found"]["original_text"] == self.fail_for:
            raise RuntimeError("model offline")
        return {"verdict": "match", "reason": "Same distinctive mark"}


class FakePhotos:
    async def put(self, data):
        raise AssertionError("The matcher should only read photos.")

    async def get(self, key):
        return key.encode()


@pytest.fixture
def llm():
    return FakeLLM()


@pytest.fixture
def photos():
    return FakePhotos()
