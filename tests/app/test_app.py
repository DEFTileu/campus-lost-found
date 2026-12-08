import asyncio
import sys
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from lostfound import app
from lostfound.config import Settings


@pytest.fixture
def components(monkeypatch):
    events = []
    bot = SimpleNamespace(session=SimpleNamespace(close=None))
    dispatcher = object()

    class Pool:
        async def open(self):
            events.append("pool opened")

        async def close(self):
            events.append("pool closed")

    async def migrate(pool):
        assert isinstance(pool, Pool)
        events.append("migrated")

    async def close_session():
        events.append("session closed")

    bot.session.close = close_session
    monkeypatch.setattr(app, "make_pool", lambda url: Pool())
    monkeypatch.setattr(app, "migrate", migrate)
    monkeypatch.setattr(app, "Settings", lambda: Settings(_env_file=None))

    def fake(name, **exports):
        module = ModuleType(name)
        vars(module).update(exports)
        monkeypatch.setitem(sys.modules, name, module)

    def worker(name, *, crashes=False):
        async def run(*args):
            stop = args[-1]
            events.append((name, stop))
            if crashes:
                raise RuntimeError("matcher failed")
            await stop.wait()
            events.append(f"{name} stopped")

        return run

    api = APIRouter()
    webhook = APIRouter()

    @api.get("/api/example")
    async def example():
        return {"example": True}

    @webhook.post("/telegram/webhook")
    async def update():
        return {"update": True}

    fake("lostfound.core.api", router=api)
    fake("lostfound.core.photos", make_photo_store=lambda settings: object())
    fake("lostfound.core.service", make_ticket_service=lambda *args: object())
    fake("lostfound.llm", make_llm=lambda settings: object())
    fake("lostfound.intake", make_intake=lambda *args: object())
    fake("lostfound.telegram.bot", make_bot=lambda settings: bot,
         make_dispatcher=lambda services: dispatcher)
    fake("lostfound.telegram.webhook", router=webhook)
    fake("lostfound.matching.worker", run_matcher=worker("matcher", crashes=True))
    fake("lostfound.telegram.notifier", run_notifier=worker("notifier"))
    fake("lostfound.telegram.scheduler", run_scheduler=worker("scheduler"))
    fake("lostfound.telegram.channel", run_channel_consumer=worker("channel"))
    return SimpleNamespace(events=events, bot=bot, dispatcher=dispatcher)


def test_app_serves_both_routers_and_static_files(components, caplog):
    application = app.create_app()
    with TestClient(application) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        page = client.get("/app/")
        assert page.status_code == 200
        assert "telegram-web-app.js" in page.text
        for asset in ("app.js", "styles.css", "strings.js"):
            assert client.get(f"/app/{asset}").status_code == 200
        assert client.get("/api/example").json() == {"example": True}
        assert client.post("/telegram/webhook").json() == {"update": True}
        assert application.state.bot is components.bot
        assert application.state.dispatcher is components.dispatcher
        assert application.state.services.settings.app_secret == ""
        workers = [event for event in components.events if isinstance(event, tuple)]
        assert {name for name, _ in workers} == {"matcher", "notifier", "scheduler", "channel"}
        (stop,) = {event for _, event in workers}
        assert isinstance(stop, asyncio.Event) and not stop.is_set()
        assert "matcher failed" in caplog.text

    assert stop.is_set()
    assert components.events[:2] == ["pool opened", "migrated"]
    assert set(components.events[-5:-2]) == {
        "notifier stopped", "scheduler stopped", "channel stopped",
    }
    assert components.events[-2:] == ["session closed", "pool closed"]


def test_app_closes_pool_after_startup_failure(components, monkeypatch):
    async def broken_migration(pool):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(app, "migrate", broken_migration)
    with pytest.raises(RuntimeError, match="migration failed"), TestClient(app.create_app()):
        pass
    assert components.events == ["pool opened", "pool closed"]
