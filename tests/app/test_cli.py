import json
import sys
from types import ModuleType

import httpx
import pytest

from lostfound import cli
from lostfound.config import Settings

TELEGRAM = "https://api.telegram.org/bot123:TEST"
MODELS = "http://models.test"
pytestmark = pytest.mark.respx(assert_all_called=False)


def telegram(result):
    return httpx.Response(200, json={"ok": True, "result": result})


@pytest.fixture
def configured(monkeypatch):
    values = Settings(
        _env_file=None,
        telegram_bot_token="123:TEST",
        telegram_channel_id="-10042",
        telegram_webhook_secret="webhook-secret",
        public_base_url="https://campus.test/",
        database_url="postgresql://test:test@localhost/test",
        llm_base_url=MODELS,
        llm_api_key="model-test-key",
        app_secret="app-test-secret",
    )
    monkeypatch.setattr(cli, "Settings", lambda: values)
    return values


@pytest.fixture
def checks(configured, respx_mock, monkeypatch):
    routes = {
        "bot": respx_mock.get(f"{TELEGRAM}/getMe").mock(
            return_value=telegram({"id": 123, "username": "campus_bot"}),
        ),
        "channel": respx_mock.post(f"{TELEGRAM}/getChatMember").mock(
            return_value=telegram({"status": "administrator", "can_post_messages": True}),
        ),
        "https": respx_mock.get("https://campus.test/healthz").respond(200),
        "models": respx_mock.get(f"{MODELS}/api/tags").respond(
            200, json={"models": [
                {"name": configured.text_model}, {"name": configured.embed_model},
                {"name": configured.vision_model},
            ]},
        ),
    }

    class Database:
        connected = False
        extension = True
        unreachable = False

        async def connect(self, url, *, connect_timeout):
            assert url == configured.database_url
            if self.unreachable:
                raise cli.psycopg.OperationalError("connection refused")
            return self

        async def __aenter__(self):
            self.connected = True
            return self

        async def __aexit__(self, *args):
            self.connected = False

        async def execute(self, query):
            assert self.connected
            assert "pg_extension" in query and "vector" in query
            return self

        async def fetchone(self):
            return (1,) if self.extension else None

    db = Database()
    monkeypatch.setattr(cli.psycopg.AsyncConnection, "connect", db.connect)
    return routes, db


@pytest.mark.parametrize("cloud", [False, True])
def test_setup_reports_success(checks, configured, respx_mock, capsys, cloud):
    routes, db = checks
    if cloud:
        configured.llm_provider = "openai_compatible"
        configured.llm_base_url = f"{MODELS}/v1/"
        routes["models"] = respx_mock.get(f"{MODELS}/v1/models").respond(
            200, json={"data": [
                {"id": configured.text_model}, {"id": configured.embed_model},
                {"id": configured.vision_model},
            ]},
        )
    assert cli.main(["setup"]) == 0
    output = capsys.readouterr().out
    for label in ("Telegram", "Канал", "HTTPS", "Postgres", "vector", "Модели", "APP_SECRET"):
        assert f"OK {label}" in output
    assert not db.connected
    assert json.loads(routes["channel"].calls.last.request.content) == {
        "chat_id": -10042, "user_id": 123,
    }
    assert all(route.called for route in routes.values())
    if cloud:
        assert "тексты и фото студентов уходят стороннему сервису" in output.lower()
        assert routes["models"].calls.last.request.headers["Authorization"] == "Bearer model-test-key"


@pytest.mark.parametrize(("failure", "message"), [
    ("bot", "Проверьте TELEGRAM_BOT_TOKEN"),
    ("channel", "право публикации"),
    ("https", "HTTP 503"),
    ("url", "укажите HTTPS-адрес"),
    ("postgres", "проверьте DATABASE_URL"),
    ("vector", "расширение vector не установлено"),
    ("models", "отсутствуют модели"),
    ("secret", "задайте APP_SECRET"),
])
def test_setup_explains_each_failure(checks, configured, capsys, failure, message):
    routes, db = checks
    match failure:
        case "bot":
            routes["bot"].respond(401)
        case "channel":
            routes["channel"].mock(
                return_value=telegram({"status": "administrator", "can_post_messages": False}),
            )
        case "https":
            routes["https"].respond(503)
        case "url":
            configured.public_base_url = "http://campus.test"
        case "postgres":
            db.unreachable = True
        case "vector":
            db.extension = False
        case "models":
            routes["models"].respond(200, json={"models": []})
        case "secret":
            configured.app_secret = "replace-me"
    assert cli.main(["setup"]) == 1
    output = capsys.readouterr().out
    assert "ОШИБКА" in output
    assert message in output
    assert "123:TEST" not in output and "model-test-key" not in output


def test_set_webhook_registers_updates_and_mini_app(configured, respx_mock, capsys):
    webhook = respx_mock.post(f"{TELEGRAM}/setWebhook").mock(return_value=telegram(True))
    menu = respx_mock.post(f"{TELEGRAM}/setChatMenuButton").mock(return_value=telegram(True))
    respx_mock.post(f"{TELEGRAM}/setMyDescription").mock(return_value=telegram(True))
    respx_mock.post(f"{TELEGRAM}/setMyCommands").mock(return_value=telegram(True))
    respx_mock.post(f"{TELEGRAM}/getChat").mock(return_value=telegram({"pinned_message": {}}))
    assert cli.main(["set-webhook"]) == 0
    assert json.loads(webhook.calls.last.request.content) == {
        "url": "https://campus.test/telegram/webhook",
        "secret_token": "webhook-secret",
        "allowed_updates": ["message", "callback_query", "channel_post"],
    }
    assert json.loads(menu.calls.last.request.content)["menu_button"] == {
        "type": "web_app", "text": "Lost & Found", "web_app": {"url": "https://campus.test/app/"},
    }
    assert "webhook-secret" not in capsys.readouterr().out


@pytest.mark.parametrize("pinned", [False, True])
def test_set_webhook_links_bot_and_channel(configured, respx_mock, monkeypatch, pinned):
    monkeypatch.setattr(configured, "telegram_channel_id", "@sdu_lf")
    for method in ("setWebhook", "setChatMenuButton"):
        respx_mock.post(f"{TELEGRAM}/{method}").mock(return_value=telegram(True))
    described = respx_mock.post(f"{TELEGRAM}/setMyDescription").mock(return_value=telegram(True))
    commands = respx_mock.post(f"{TELEGRAM}/setMyCommands").mock(return_value=telegram(True))
    chat = {"id": -1, "pinned_message": {"message_id": 1}} if pinned else {"id": -1}
    respx_mock.post(f"{TELEGRAM}/getChat").mock(return_value=telegram(chat))
    respx_mock.get(f"{TELEGRAM}/getMe").mock(return_value=telegram({"username": "sdu_bot"}))
    sent = respx_mock.post(f"{TELEGRAM}/sendMessage").mock(return_value=telegram({"message_id": 7}))
    pin = respx_mock.post(f"{TELEGRAM}/pinChatMessage").mock(return_value=telegram(True))
    assert cli.main(["set-webhook"]) == 0
    descriptions = [json.loads(call.request.content) for call in described.calls]
    assert {d.get("language_code") for d in descriptions} == {None, "ru", "kk", "en"}
    assert all("https://t.me/sdu_lf" in d["description"] for d in descriptions)
    menus = {c.get("language_code"): c["commands"] for c in (json.loads(call.request.content) for call in commands.calls)}
    assert set(menus) == {None, "ru", "kk", "en"} and menus[None] == menus["ru"]
    assert [item["command"] for item in menus["en"]] == ["start", "my", "cancel", "help", "terms", "privacy"]
    assert menus["kk"][1]["description"] == "Менің хабарландыруларым мен сәйкестіктер"
    if pinned:
        assert not sent.called
        return
    buttons = json.loads(sent.calls.last.request.content)["reply_markup"]["inline_keyboard"]
    assert [row[0]["url"] for row in buttons] == ["https://t.me/sdu_bot", "https://t.me/sdu_bot?start=app"]
    assert buttons[0][0]["text"] == "Написать боту · Ботқа жазу · Message the bot"
    assert json.loads(sent.calls.last.request.content)["text"].startswith("SDU Lost & Found. Потеряли")
    assert json.loads(pin.calls.last.request.content) == {
        "chat_id": "@sdu_lf", "message_id": 7, "disable_notification": True,
    }


@pytest.mark.parametrize("passes", [False, True])
def test_eval_prints_report_and_uses_quality_gate(configured, monkeypatch, capsys, tmp_path, passes):
    dataset = tmp_path / "pairs.jsonl"
    llm = object()
    provider = ModuleType("lostfound.llm")
    provider.make_llm = lambda settings: llm
    provider.ModelError = RuntimeError
    evaluate = ModuleType("lostfound.matching.evaluate")

    async def run_eval(path, model, community):
        assert path == dataset and model is llm
        assert community.languages
        return {"passes_70": passes, "precision": 0.8 if passes else 0.6}

    evaluate.run_eval = run_eval
    monkeypatch.setitem(sys.modules, provider.__name__, provider)
    monkeypatch.setitem(sys.modules, evaluate.__name__, evaluate)
    assert cli.main(["eval", str(dataset)]) == int(not passes)
    assert json.loads(capsys.readouterr().out)["passes_70"] is passes


def test_eval_reports_model_outage_with_exit_code_2(configured, monkeypatch, capsys, tmp_path):
    class Outage(Exception):
        pass

    provider = ModuleType("lostfound.llm")
    provider.make_llm = lambda settings: object()
    provider.ModelError = Outage
    evaluate = ModuleType("lostfound.matching.evaluate")

    async def run_eval(path, model, community):
        raise Outage("Model connection failed after retry")

    evaluate.run_eval = run_eval
    monkeypatch.setitem(sys.modules, provider.__name__, provider)
    monkeypatch.setitem(sys.modules, evaluate.__name__, evaluate)
    assert cli.main(["eval", str(tmp_path / "pairs.jsonl")]) == 2
    assert "Модель недоступна" in capsys.readouterr().err
