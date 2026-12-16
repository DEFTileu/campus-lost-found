"""ASGI application and lifecycle for the campus services."""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .config import Settings, load_community
from .core.db import make_pool, migrate
from .services import Services

log = logging.getLogger(__name__)


async def _run(worker, *args) -> None:
    try:
        await worker(*args)
    except Exception:
        log.exception("Background task %s failed", worker.__name__)


def create_app() -> FastAPI:
    from .core.api import router as api_router
    from .telegram.webhook import router as webhook_router

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from .core.photos import make_photo_store
        from .core.service import make_ticket_service
        from .intake import make_intake
        from .llm import make_llm
        from .matching.worker import run_matcher
        from .telegram.bot import make_bot, make_dispatcher
        from .telegram.channel import run_channel_consumer
        from .telegram.notifier import run_notifier
        from .telegram.scheduler import run_scheduler

        settings = Settings()
        community = load_community(settings.community_file)
        async with AsyncExitStack() as stack:
            pool = make_pool(settings.database_url)
            stack.push_async_callback(pool.close)
            await pool.open()
            await migrate(pool)

            llm = make_llm(settings)
            photos = make_photo_store(settings)
            tickets = make_ticket_service(pool, community, settings)
            intake = make_intake(pool, llm, tickets, photos, community, settings)
            services = Services(pool, settings, community, llm, photos, tickets, intake)
            app.state.services = services

            bot = make_bot(settings)
            stack.push_async_callback(bot.session.close)
            app.state.bot = bot
            app.state.dispatcher = make_dispatcher(services)

            stop = asyncio.Event()
            tasks = [
                asyncio.create_task(_run(run_matcher, pool, llm, photos, community, settings, stop)),
                asyncio.create_task(_run(run_notifier, pool, bot, photos, community, settings, stop)),
                asyncio.create_task(_run(run_scheduler, pool, tickets, stop)),
                asyncio.create_task(
                    _run(run_channel_consumer, pool, bot, tickets, photos, community, settings, stop)
                ),
            ]
            try:
                yield
            finally:
                stop.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="Campus Lost & Found", lifespan=lifespan)
    app.include_router(api_router)
    app.include_router(webhook_router)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    webapp = Path(__file__).resolve().parents[1] / "webapp"
    app.mount("/app", StaticFiles(directory=webapp, html=True), name="miniapp")
    return app
