# campus-lost-found

[English](README.md) · Русский

[![CI](https://github.com/DEFTileu/campus-lost-found/actions/workflows/ci.yml/badge.svg)](https://github.com/DEFTileu/campus-lost-found/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A self-hosted Telegram lost and found for campuses and other communities.
Report an item through the bot or Mini App and get notified about possible matches.

Студент описывает потерю или находку в боте либо в Mini App и проверяет карточку перед сохранением. Агенты на LangGraph извлекают детали, ищут похожие тикеты в Postgres с pgvector и проверяют возможные совпадения. Бот сообщает о совпадении и помогает сторонам обменяться контактами. У каждого сообщества свой бот, база и настройки. [Архитектура](docs/architecture.md)

## Запуск

1. Создайте бота через [@BotFather](https://t.me/BotFather) командой `/newbot`. Сохраните токен в `TELEGRAM_BOT_TOKEN`.
2. Если нужна публикация в Telegram, создайте канал и добавьте бота в администраторы с правом «Публикация сообщений». Укажите `@username` канала или его числовой ID в `TELEGRAM_CHANNEL_ID`. Без канала оставьте поле пустым.
3. Подготовьте публичный HTTPS-адрес, который направляет запросы на порт `8000`. Для демо запустите Quick Tunnel на машине с Docker и оставьте его открытым. Подставьте выданный HTTPS-адрес в `PUBLIC_BASE_URL`. [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

   ```sh
   cloudflared tunnel --url http://127.0.0.1:8000
   ```

4. Скопируйте файлы конфигурации.

   ```sh
   cp .env.example .env
   cp community.example.yaml community.yaml
   ```

   Заполните в `.env` токен, канал и HTTPS-адрес. Сгенерируйте две разные случайные строки для `APP_SECRET` и `TELEGRAM_WEBHOOK_SECRET`. Укажите имя, часовой пояс, языки и места кампуса в `community.yaml`. Секцию `emoji` удалите, если у владельца бота нет Telegram Premium.

   ```sh
   python3 -c 'import secrets; print(secrets.token_hex(32)); print(secrets.token_hex(32))'
   ```

   При запуске с Postgres из Compose замените `localhost` на `postgres` в `DATABASE_URL`. Пример для локального демо:

   ```dotenv
   DATABASE_URL=postgresql://lostfound:lostfound@postgres:5432/lostfound
   ```

   Для своей установки задайте `POSTGRES_PASSWORD` в `.env` и укажите тот же пароль в `DATABASE_URL`. Фото хранятся в томе `photos` при `PHOTO_DIR=./photos`.

5. Выберите сервер моделей и запустите сервисы.

   - **Ollama в Docker.** Укажите `LLM_BASE_URL=http://ollama:11434` в `.env` и загрузите модели из конфигурации. Ниже команды для тегов по умолчанию.

     ```sh
     docker compose --profile ollama up -d --build
     docker compose exec ollama ollama pull qwen3:4b-instruct
     docker compose exec ollama ollama pull qwen3-embedding:4b
     docker compose exec ollama ollama pull qwen3-vl:8b-instruct
     ```

   - **Ollama на macOS.** Docker на macOS не даёт Ollama доступ к видеокарте. Запустите Ollama прямо на Mac и выполните те же три команды `ollama pull` на машине. Укажите `LLM_BASE_URL=http://host.docker.internal:11434`, затем запустите Compose. [Ollama для macOS](https://ollama.com/download/mac)
   - **OpenAI-совместимый сервер.** Задайте `LLM_PROVIDER=openai_compatible`, `LLM_BASE_URL`, ключ при необходимости и имена трёх моделей. Запустите Compose без профиля Ollama. При работе с облачным сервером тексты и фото студентов уходят стороннему сервису.
   - **Claude.** Задайте `LLM_PROVIDER=anthropic`, ключ Claude API в `LLM_API_KEY`, `TEXT_MODEL` и `VISION_MODEL` равными `claude-opus-5-5`, `LLM_REASONING_EFFORT=low`. Тексты и фото уходят в Anthropic. Эмбеддинги остаются в локальной Ollama по `LLM_BASE_URL`, поэтому Ollama с моделью эмбеддингов нужна и здесь.

   Для моделей вне Compose:

   ```sh
   docker compose up -d --build
   ```

6. Проверьте настройки и зарегистрируйте webhook и кнопку Mini App.

   ```sh
   docker compose exec app lostfound setup
   docker compose exec app lostfound set-webhook
   ```

   Откройте чат с ботом, нажмите «Старт» и запустите Lost & Found из меню. Если адрес туннеля изменится, обновите `PUBLIC_BASE_URL`, пересоздайте контейнер `app` и снова выполните `set-webhook`.

## Языки

Все тексты бота и Mini App лежат в `locales/`, по одному JSON-файлу на язык. Чтобы добавить язык, скопируйте `locales/en.json` в `locales/<код>.json` (двухбуквенный код, который сообщает Telegram, например `uz.json`), переведите значения, не трогая ключи и `{подстановки}`, и добавьте код в `languages` в `community.yaml`. Непереведённый текст показывается по-английски. `uv run pytest tests/test_locales.py` проверит, что в файле есть все ключи.

## Админка

Задайте `ADMIN_TG_IDS=123456789,987654321` в конфигурации сервера. Вкладка «Админ» доступна только этим пользователям.

- «Очередь» показывает заявки на проверке, спорные передачи и ожидание ответа.
- «Заявки» позволяет искать по предмету, месту или номеру, проверить оригинал и управлять публикацией. Статус `pending` блокирует показ до решения сотрудника. Режим `masked` скрывает исходный текст, место и фото. Для постов, внесённых вручную в Telegram, исходное сообщение нужно менять в самом канале.
- «Бюро» показывает вещи на хранении. Для приёма откройте заявку о находке и введите место хранения. Для выдачи нужна одна связанная пара. Передача учитывается как возврат только после подтверждения владельца.
- «Ещё» содержит рассылку с предпросмотром, аналитику, журнал и список администраторов. Рассылка ставится в очередь доставки после подтверждения.

Решение модели о проверке дополняют правила сервера. При изменении схемы ответа модели или её недоступности проверьте очередь вручную. Старые публикации автоматически не проверяются повторно.

## Обслуживание

Схема базы создаётся при старте приложения. Для отдельного запуска миграции используйте `docker compose exec app lostfound migrate`.

После смены `EMBED_MODEL` загрузите новую модель, пересоздайте контейнер с обновлённой конфигурацией и пересчитайте векторы:

```sh
docker compose up -d --force-recreate app
docker compose exec app lostfound reindex
```

Проверьте качество сопоставления на своём размеченном наборе. Формат набора и метрики описаны в документации оценки.

```sh
docker compose run --rm -v "$PWD/eval:/datasets:ro" app lostfound eval /datasets/sample.jsonl
```

`sample.jsonl` содержит синтетические пары. Для оценки своей модели замените путь файлом с размеченными парами. При точности ниже 70% команда завершится с кодом `1`. [Документация оценки](eval/README.md)

## Приватность

При локальной Ollama запросы к модели остаются на вашем сервере. При `LLM_PROVIDER=openai_compatible` Ollama заменяется настроенным сервером, который получает тексты и фотографии. При `LLM_PROVIDER=anthropic` тексты и фотографии получает Anthropic, а эмбеддинги считает локальная Ollama. Проверьте, кто управляет этим сервером и как он хранит данные.

Личные данные проверяет код, а не модель. Прежде чем отправить фото модели, бот спрашивает, нет ли на нём документов, лиц или номеров телефонов, и можно отправить текст без фото. Из всего текста для модели код убирает телефоны, почты, ссылки, @username, номера документов и имя после «меня зовут». Объявления, где упомянуты паспорт, студенческий или банковская карта, ждут администратора.

При включённой публикации в канал попадают описание вещи, место, дата и фото обычных предметов. Фото документов, имена авторов и контактные данные исключаются из публикации. Контакты получают только нашедший и тот, кто нажал «Это моя», сразу после нажатия. Нажать может любой, кто видит находку, поэтому перед передачей спросите приметы, которых нет в объявлении. По находкам, опубликованным до этого изменения, бот сначала спрашивает нашедшего.

## Лицензия

[MIT](LICENSE).
