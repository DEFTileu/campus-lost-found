# campus-lost-found

English · [Русский](README.ru.md)

[![CI](https://github.com/DEFTileu/campus-lost-found/actions/workflows/ci.yml/badge.svg)](https://github.com/DEFTileu/campus-lost-found/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A self-hosted Telegram lost and found for campuses, offices, dorms and other communities.

People write to a Telegram bot in their own words, such as "lost my black wallet in the library yesterday" or "found AirPods in room F203 around 3pm". They can add a photo. The bot asks what is missing, shows a card to confirm and saves the post. It looks for matching posts and tells the owner. When the owner taps "That's mine", both people get each other's contact at once. Each community runs its own bot, database and settings.

The bot was built for SDU in Kazakhstan and speaks Russian, Kazakh and English. Places, categories, languages and limits live in one YAML file, so you can set it up for your own community without code changes.

## Features

- People describe the item in free text in the bot or fill in a form in the Telegram Mini App. A LangGraph agent extracts the kind, item, place, date and time, asks follow-up questions and never saves anything without confirmation.
- A vision model describes each photo for matching and warns when the photo and the text disagree, such as a thermos in the text and a charger in the photo.
- Postgres with pgvector finds similar posts, a vision model judges each candidate pair, and the bot notifies the owner.
- When the owner taps “That’s mine”, both people get each other’s contact at once. The finder is told this before posting.
- Each post can also go to a Telegram channel, and the post is marked when the item is returned. Posts written in the channel are read back into the bot.
- Finders are offered to leave items at your desk. Admins record what is stored on which shelf and hand it out to the owner.
- Admins get their own Mini App tab with a review queue, moderation, desk custody, broadcasts, analytics and an action log.
- Posts with documents, faces or contact details wait for an admin. Before a photo goes to the model, the bot asks whether it shows personal data (see [Privacy](#privacy)). `/terms` and `/privacy` show your terms of use and privacy policy in every language.
- It runs on local [Ollama](https://ollama.com) models by default and can also use Claude or any OpenAI-compatible API, such as Gemini.

## Quick start

You need Docker with Compose, a Telegram account and a public HTTPS address. A free Cloudflare Quick Tunnel is enough for a demo.

1. **Create a bot.** Send `/newbot` to [@BotFather](https://t.me/BotFather) and keep the token.
2. **Optional: create a channel.** Add the bot as an admin with the "Post messages" right.
3. **Get an HTTPS address** that forwards to port `8000`. For a demo, keep this running on the Docker machine and copy the `https://…trycloudflare.com` address it prints ([Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)):

   ```sh
   cloudflared tunnel --url http://127.0.0.1:8000
   ```

4. **Configure.**

   ```sh
   git clone https://github.com/DEFTileu/campus-lost-found.git
   cd campus-lost-found
   cp .env.example .env
   cp community.example.yaml community.yaml
   python3 -c 'import secrets; print(secrets.token_hex(32)); print(secrets.token_hex(32))'
   ```

   In `.env`:
   - Set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` (a `@username` or numeric ID, or empty) and `PUBLIC_BASE_URL`.
   - Put the two random strings into `APP_SECRET` and `TELEGRAM_WEBHOOK_SECRET`.
   - With the Postgres from Compose, use `DATABASE_URL=postgresql://lostfound:lostfound@postgres:5432/lostfound`. For a real deployment, set `POSTGRES_PASSWORD` and use the same password in `DATABASE_URL`.

   In `community.yaml`, set your community's name, time zone, languages, places and the desk. Delete the `emoji` section unless the bot owner has Telegram Premium.

5. **Choose the models and start.** Pick one:

   - **Ollama in Docker** (Linux with a GPU, or CPU for a slow demo). Set `LLM_BASE_URL=http://ollama:11434`, then:

     ```sh
     docker compose --profile ollama up -d --build
     docker compose exec ollama ollama pull qwen3:4b-instruct
     docker compose exec ollama ollama pull qwen3-embedding:4b
     docker compose exec ollama ollama pull qwen3-vl:8b-instruct
     ```

   - **Ollama on a Mac.** Docker on macOS can't reach the GPU, so [install Ollama](https://ollama.com/download/mac) on the Mac itself and run the three `ollama pull` commands there. Set `LLM_BASE_URL=http://host.docker.internal:11434` and run `docker compose up -d --build`.
   - **Claude.** Set `LLM_PROVIDER=anthropic`, `LLM_API_KEY=<Claude API key>`, `TEXT_MODEL=claude-opus-5-5`, `VISION_MODEL=claude-opus-5-5` and `LLM_REASONING_EFFORT=low`. Claude has no embeddings API, so `EMBED_MODEL` still runs on Ollama at `LLM_BASE_URL`.
   - **An OpenAI-compatible API.** Set `LLM_PROVIDER=openai_compatible`, `LLM_BASE_URL`, `LLM_API_KEY` and the three model names. `.env.example` has a Gemini example. On Gemini's free tier, Google may use your requests to improve its products, and the rate limits are too low for a busy bot.

6. **Check the setup and register the webhook.**

   ```sh
   docker compose exec app lostfound setup
   docker compose exec app lostfound set-webhook
   ```

   `setup` checks Telegram, the channel, HTTPS, Postgres and the models, and says what to fix. Open the bot in Telegram and press Start. If the tunnel address changes, update `PUBLIC_BASE_URL`, run `docker compose up -d app` and run `set-webhook` again.

## Set it up for your community

`community.yaml` holds everything specific to one community:

| Key | What it does |
|---|---|
| `name`, `timezone` | Shown in messages; dates such as "yesterday" are read in this time zone. |
| `languages` | Language codes, each with a file in `locales/`, such as `[ru, kk, en]`. The first one is the default for replies and channel posts. |
| `places` | Canonical place names with aliases in any language, such as `library: [библиотека, кітапхана, library, lib]`. The first alias is how posts show the place. |
| `categories` | Item categories for filters and statistics. |
| `brand_synonyms` | Brand spellings that mean the same, such as `apple: [iphone, airpods, айфон]`. |
| `limits` | Open posts per person, alerts per day, how long posts stay open, reminder timings. |
| `limits.min_similarity` | Minimum cosine similarity after hybrid ranking. Defaults to 0.45 for Anthropic with `qwen3-embedding:4b`. Other setups have no cutoff by default. Set `-1` to disable it. |
| `desk` | Where and when your lost and found desk takes items, per language. Leave it out if you have no desk. |
| `emoji` | Optional Telegram custom emoji for badges. |

### Add a language

All texts of the bot and the Mini App live in `locales/`, one JSON file per language. Russian, Kazakh and English come with the repository.

1. Copy `locales/en.json` to `locales/<code>.json`, using the two-letter code Telegram reports for that language, such as `uz.json`.
2. Translate the values. Keep the keys and the `{placeholders}` as they are. A text you leave out is shown in English.
3. Add the code to `languages` in `community.yaml`, restart the app and run `set-webhook` to update the bot description.

`uv run pytest tests/test_locales.py` checks that your file has every key and placeholder. Pull requests with new languages are welcome.

Before the model reads a message, the bot guesses its language from the letters. That guess knows only Russian, Kazakh and English, so for other languages the bot starts with the person's Telegram language and the model picks the language once it reads the text.

## Admins

List admin Telegram IDs in `ADMIN_TG_IDS=123456789,987654321`. They get an Admin tab in the Mini App:

- **Queue**: posts waiting for review, disputed handovers and unanswered claims.
- **Reports**: search by item, place or number, see the original, and publish, hold, hide or mask a post.
- **Desk**: items held at the desk. Receive a found item onto a shelf and hand it to its owner.
- **More**: broadcasts with a preview, analytics, the action log and the admin list.

## Privacy

Decide where the models run before you launch, and tell people. `/privacy` shows them what happens to their data in your setup.

- With local Ollama, texts and photos stay on your server.
- With a cloud model (Claude or an OpenAI-compatible API), texts and photos go to that provider.

Either way, personal data is checked by code, not by a model. Before a photo reaches the model, the bot asks whether it shows documents, faces or phone numbers, and the person can send the text without the photo. Phone numbers, emails, links, @usernames, document numbers and a name after "my name is" are cut from all text sent to the model. Posts that mention a passport, a student ID or a bank card wait for an admin.

In the channel, posts show the item, place, date and photos of ordinary items. Photos of documents, authors' names and contact details are kept out. Contacts go only to the finder and the person who taps “That’s mine”, as soon as they tap it. Anyone who can see a find can tap it, so finders should ask about marks the post leaves out.

Each Claude response writes an `anthropic_usage` JSON line with the stage, model, image count and input and output tokens. These counts are available with `LLM_LOG=0` and contain no student text.

`LLM_LOG=1` prints every model request and answer to `docker compose logs app`. That log includes people's messages, so turn it off when you are done debugging.

Check your local data protection law before launching. A cloud model may count as a cross-border transfer of personal data.

## Commands

Run inside the app container, for example `docker compose exec app lostfound setup`.

| Command | What it does |
|---|---|
| `setup` | Checks the configuration and prints what to fix. |
| `set-webhook` | Registers the webhook, the Mini App menu button and the bot description, and pins a welcome post in the channel. |
| `migrate` | Creates or updates the database schema. The app also does this on start. |
| `reindex` | Recomputes all embeddings. Run it after changing `EMBED_MODEL`. |
| `eval <file.jsonl>` | Measures matching accuracy on labelled pairs. See [eval/README.md](eval/README.md) (in Russian). |

## How it works

```
Telegram ─► webhook ─► intake agent (LangGraph) ─► confirmation card ─► ticket in Postgres
                                                                            │
                     notifications ◄── matching agent: pgvector search + vision judge
```

For Telegram chats with Claude, the bot can read a caption and one photo together. It resolves simple date and place answers locally. The matcher writes the English search description after confirmation and compares up to five candidates per request. Identical evidence shares one verdict while each ticket keeps its own match and notification state.

Each message goes through the intake agent. It checks the photo, describes it, extracts the fields, asks about anything missing, and saves the post after confirmation. A background worker embeds the new post, finds candidates with pgvector, asks a vision model to judge each pair and queues notifications. An outbox table delivers Telegram messages and channel posts with retries. [docs/architecture.md](docs/architecture.md) (in Russian) covers the components, state machines and edge cases.

| Folder | Contents |
|---|---|
| `lostfound/telegram` | Bot handlers, texts, notifications, channel |
| `lostfound/intake` | The intake agent |
| `lostfound/matching` | Search, the vision judge, evaluation |
| `lostfound/core` | Database, business rules, Mini App API, admin |
| `lostfound/llm` | Clients for Ollama, Claude and OpenAI-compatible APIs |
| `webapp` | The Mini App (plain HTML, CSS and JavaScript) |
| `locales` | All texts, one JSON file per language |

## Development

You need Python 3.12, [uv](https://docs.astral.sh/uv/) and Docker for a test database.

```sh
uv sync --extra dev
docker run -d --rm --name lf-test-pg -p 55432:5432 -e POSTGRES_PASSWORD=pg pgvector/pgvector:pg17
TEST_DATABASE_URL=postgresql://postgres:pg@localhost:55432/postgres uv run pytest -q
uv run ruff check
```

Tests mock Telegram and the models, so they need no tokens or GPU. Issues and pull requests are welcome.

## License

[MIT](LICENSE). Use it, change it and run it for your community.
