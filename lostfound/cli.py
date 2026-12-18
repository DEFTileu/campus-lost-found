"""Commands for running and managing a campus instance."""

import argparse
import asyncio
import json
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psycopg

from .config import Settings, load_community
from .core.db import make_pool, migrate
from .llm import openai_base
from .telegram.buttons import channel_url
from .telegram.i18n import tr


def _https_base(settings: Settings) -> str:
    value = settings.public_base_url.rstrip("/")
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("укажите HTTPS-адрес приложения в PUBLIC_BASE_URL")
    if url.path or url.query or url.fragment:
        raise ValueError("PUBLIC_BASE_URL должен содержать только HTTPS-адрес без пути и параметров")
    return value


async def _telegram(client: httpx.AsyncClient, token: str, method: str, **payload):
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("проверьте TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        response = await (client.post(url, json=payload) if payload else client.get(url))
        response.raise_for_status()
        body = response.json()
        if body["ok"] is True:
            return body["result"]
    except httpx.HTTPStatusError as exc:
        raise ValueError(f"{method}: HTTP {exc.response.status_code}") from None
    except httpx.RequestError:
        raise ValueError(f"{method}: нет соединения с Telegram") from None
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError(f"{method}: Telegram вернул неожиданный ответ")


async def _check_telegram(client: httpx.AsyncClient, settings: Settings, report) -> None:
    token = settings.telegram_bot_token
    try:
        me = await _telegram(client, token, "getMe")
        bot_id = me["id"]
    except (ValueError, KeyError, TypeError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "getMe вернул неожиданный ответ"
        report("Telegram", False, f"{detail}. Проверьте TELEGRAM_BOT_TOKEN и связь с Telegram")
        if settings.telegram_channel_id:
            print("ПРОПУСК Канал. Проверка прав требует успешного getMe.")
        return
    report("Telegram", True, f"бот @{me.get('username', bot_id)}")
    channel_id = settings.telegram_channel_id
    if not channel_id:
        report("Канал", True, "не задан, публикация в канал отключена")
        return
    try:
        chat = int(channel_id) if channel_id.lstrip("-").isdigit() else channel_id
        member = await _telegram(client, token, "getChatMember", chat_id=chat, user_id=bot_id)
        if member["status"] != "administrator" or not member.get("can_post_messages"):
            raise ValueError("добавьте бота в администраторы канала и дайте право публикации")
    except ValueError as exc:
        report("Канал", False, f"{exc}. Проверьте TELEGRAM_CHANNEL_ID")
    except (KeyError, TypeError):
        report("Канал", False, "Telegram вернул неожиданный ответ getChatMember")
    else:
        report("Канал", True, "бот может публиковать сообщения")


async def _check_database(settings: Settings, report) -> None:
    try:
        async with await psycopg.AsyncConnection.connect(
            settings.database_url, connect_timeout=5,
        ) as conn:
            report("Postgres", True, "подключение установлено")
            cursor = await conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            if await cursor.fetchone():
                report("vector", True, "расширение установлено")
            else:
                report("vector", False, "расширение vector не установлено. Запустите lostfound migrate")
    except psycopg.Error:
        report("Postgres", False, "проверьте DATABASE_URL, доступность и права пользователя Postgres")


async def _check_claude(settings: Settings, report) -> None:
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=settings.llm_api_key or None, max_retries=0, timeout=10)
    model = settings.text_model
    try:
        for model in dict.fromkeys((settings.text_model, settings.vision_model)):
            await client.models.retrieve(model)
    except anthropic.NotFoundError:
        report("Claude", False, f"нет модели {model}. Проверьте TEXT_MODEL и VISION_MODEL")
    except anthropic.APIStatusError as exc:
        report("Claude", False, f"HTTP {exc.status_code}. Проверьте LLM_API_KEY")
    except anthropic.APIError:
        report("Claude", False, "API Anthropic недоступен")
    else:
        report("Claude", True, "ключ и модели работают")


async def _check_models(client: httpx.AsyncClient, settings: Settings, report) -> None:
    base = settings.llm_base_url.rstrip("/")
    required = {settings.text_model, settings.embed_model, settings.vision_model}
    if settings.llm_provider == "anthropic":  # chat goes to Claude, embeddings stay on Ollama
        await _check_claude(settings, report)
        required = {settings.embed_model}
    cloud = settings.llm_provider == "openai_compatible"
    if cloud:
        url = f"{openai_base(base)}/models"
        headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
    else:
        url = f"{base}/api/tags"
        headers = {}
    try:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        data = response.json()
        if cloud:
            available = {model["id"].removeprefix("models/") for model in data["data"]}
        else:
            available = {model.get("name") or model["model"] for model in data["models"]}
            available |= {model.removesuffix(":latest") for model in available}
    except httpx.HTTPStatusError as exc:
        report("Модели", False, f"HTTP {exc.response.status_code}. Проверьте LLM_BASE_URL и LLM_API_KEY")
    except (httpx.RequestError, httpx.InvalidURL):
        report("Модели", False, "сервер моделей недоступен. Проверьте LLM_BASE_URL")
    except (KeyError, TypeError, ValueError):
        report("Модели", False, "сервер вернул неожиданный список моделей")
    else:
        missing = sorted(required - available)
        if missing:
            report("Модели", False, f"отсутствуют модели: {', '.join(missing)}")
        else:
            report("Модели", True, "модели настроены")


async def _setup(settings: Settings) -> int:
    ok = True

    def report(label: str, passed: bool, detail: str) -> None:
        nonlocal ok
        ok &= passed
        print(f"{'OK' if passed else 'ОШИБКА'} {label}. {detail}")

    if settings.llm_provider != "ollama":
        print("ВНИМАНИЕ. Тексты и фото студентов уходят стороннему сервису при работе приложения.")

    async with httpx.AsyncClient(timeout=10) as client:
        await _check_telegram(client, settings, report)
        try:
            response = await client.get(f"{_https_base(settings)}/healthz")
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            report("HTTPS", False, f"/healthz ответил HTTP {exc.response.status_code}")
        except (httpx.RequestError, httpx.InvalidURL):
            report("HTTPS", False, "публичный /healthz недоступен. Проверьте HTTPS и прокси")
        except ValueError as exc:
            report("HTTPS", False, str(exc))
        else:
            report("HTTPS", True, "/healthz отвечает")
        await _check_database(settings, report)
        await _check_models(client, settings, report)

    if settings.app_secret.strip() not in ("", "replace-me"):
        report("APP_SECRET", True, "задан")
    else:
        report("APP_SECRET", False, "задайте APP_SECRET случайной строкой")
    return int(not ok)


async def _set_webhook(settings: Settings) -> int:
    try:
        base = _https_base(settings)
        secret = settings.telegram_webhook_secret
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret) or secret == "replace-with-random-string":
            raise ValueError("задайте случайный TELEGRAM_WEBHOOK_SECRET из A-Z, a-z, 0-9, _ или -")
        async with httpx.AsyncClient(timeout=10) as client:
            await _telegram(
                client, settings.telegram_bot_token, "setWebhook",
                url=f"{base}/telegram/webhook", secret_token=secret,
                allowed_updates=["message", "callback_query", "channel_post"],
            )
            print("Webhook настроен.")
            await _telegram(
                client, settings.telegram_bot_token, "setChatMenuButton",
                menu_button={"type": "web_app", "text": "Lost & Found", "web_app": {
                    "url": f"{base}/app/",
                }},
            )
            print("Кнопка Mini App добавлена в меню бота.")
            await _link_bot_and_channel(client, settings)
    except ValueError as exc:
        print(f"ОШИБКА. {exc}")
        return 1
    return 0


_COMMANDS = ("start", "my", "cancel", "help", "terms", "privacy")


async def _link_bot_and_channel(client: httpx.AsyncClient, settings: Settings) -> None:
    token, channel = settings.telegram_bot_token, settings.telegram_channel_id
    community = load_community(settings.community_file)
    url = channel_url(channel)
    # Shown on the bot's empty chat ("What can this bot do?"); the default language also covers everyone else.
    for lang in community.languages:
        line = tr(lang, "channel_line").format(url=url) if url else ""
        description = tr(lang, "description").format(name=community.name, channel=line)
        await _telegram(client, token, "setMyDescription", description=description, language_code=lang)
        if lang == community.default_language:
            await _telegram(client, token, "setMyDescription", description=description)
    print("Описание бота обновлено.")
    # The command list Telegram suggests after "/"; without it the commands work but nobody sees them.
    for lang in community.languages:
        menu = [{"command": name, "description": tr(lang, f"command_{name}")} for name in _COMMANDS]
        await _telegram(client, token, "setMyCommands", commands=menu, language_code=lang)
        if lang == community.default_language:
            await _telegram(client, token, "setMyCommands", commands=menu)
    print("Команды бота добавлены в меню.")
    if not channel:
        return
    # One pinned post leads channel readers to the bot; skip it if anything is already pinned.
    if "pinned_message" in await _telegram(client, token, "getChat", chat_id=channel):
        return
    bot = f"https://t.me/{(await _telegram(client, token, 'getMe'))['username']}"
    welcome = "\n\n".join(tr(lang, "welcome").format(name=community.name) for lang in community.languages)
    post = await _telegram(client, token, "sendMessage", chat_id=channel, text=welcome, reply_markup={
        "inline_keyboard": [
            [{"text": " · ".join(tr(lang, "message_bot") for lang in community.languages), "url": bot}],
            [{"text": "Mini App", "url": f"{bot}?start=app"}],
        ],
    })
    await _telegram(
        client, token, "pinChatMessage",
        chat_id=channel, message_id=post["message_id"], disable_notification=True,
    )
    print("В канале закреплён пост со ссылкой на бота.")


@asynccontextmanager
async def _pool(settings: Settings):
    pool = make_pool(settings.database_url)
    try:
        await pool.open()
        yield pool
    finally:
        await pool.close()


async def _migrate(settings: Settings) -> int:
    async with _pool(settings) as pool:
        await migrate(pool)
    print("Схема базы данных обновлена.")
    return 0


async def _reindex(settings: Settings) -> int:
    from .llm import make_llm
    from .matching.reindex import reindex

    async with _pool(settings) as pool:
        count = await reindex(pool, make_llm(settings))
    print(f"Переиндексировано тикетов: {count}")
    return 0


async def _eval(settings: Settings, path: Path) -> int:
    from .llm import ModelError, make_llm
    from .matching.evaluate import run_eval

    try:
        result = await run_eval(path, make_llm(settings), load_community(settings.community_file))
    except ModelError as exc:
        print(f"Модель недоступна, оценка не посчитана: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result.get("passes_70") is False)  # 1: precision below 70%


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lostfound")
    commands = parser.add_subparsers(dest="command", required=True)
    handlers = {
        "migrate": _migrate, "setup": _setup, "reindex": _reindex,
        "eval": _eval, "set-webhook": _set_webhook,
    }
    for name in handlers:
        command = commands.add_parser(name)
        if name == "eval":
            command.add_argument("path", type=Path)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    if args.command == "serve":
        import uvicorn

        uvicorn.run("lostfound.app:create_app", factory=True, host=args.host, port=args.port)
        return 0

    params = [args.path] if args.command == "eval" else []
    return asyncio.run(handlers[args.command](Settings(), *params))
