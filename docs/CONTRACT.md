# Контракт между частями

Архитектура — в [architecture.md](architecture.md). Здесь — то, что нужно, чтобы 5 частей, написанные параллельно, сошлись.

## Общее ядро (уже есть, не менять без согласования)

| Файл | Что |
|---|---|
| `lostfound/domain.py` | Общие типы: `Actor`, `Draft`, `Ticket`, `Match`, `PublicCard`, `IntakeReply`, `MyTickets`, `Verdict` |
| `lostfound/contracts.py` | Интерфейсы: `LLMClient`, `PhotoStore`, `TicketService`, `IntakeService`, `Judge` |
| `lostfound/config.py` | `Settings` из `.env`, `Community` из `community.yaml` |
| `lostfound/services.py` | Контейнер `Services` на `app.state.services` |
| `lostfound/core/schema.sql` | Схема Postgres + pgvector |
| `lostfound/core/db.py` | `make_pool`, `migrate` |
| `lostfound/core/outbox.py` | `emit`, `claim_next`, `done`, `fail`, `requeue_dead`, `send_msg`, `take_alert_quota` |
| `tests/conftest.py` | фикстуры `pool` (чистая схема на тест) и `community` |

Если ядру не хватает поля или функции — не меняйте ядро. Напишите об этом в финальном ответе: что и зачем. Добавлять зависимости в `pyproject.toml` тоже нельзя; нужную библиотеку назовите в ответе.

## Владение файлами

| Часть | Владеет | Фабрики, которые обязана отдать |
|---|---|---|
| 1. Core | `lostfound/core/` (кроме файлов ядра), `tests/core/` | `core.service.make_ticket_service(pool, community, settings) -> TicketService`; `core.photos.make_photo_store(settings) -> PhotoStore`; `core.api.router` (FastAPI `APIRouter`); `core.auth.verify_init_data(init_data, bot_token) -> Actor`; `core.service.confirm_token(app_secret, draft_id, version, owner_tg_id) -> str` |
| 2. LLM + Intake | `lostfound/llm/`, `lostfound/intake/`, `tests/intake/`, `tests/llm/` | `llm.make_llm(settings) -> LLMClient`; `intake.make_intake(pool, llm, tickets, photos, community, settings) -> IntakeService` |
| 3. Matching + eval | `lostfound/matching/`, `tests/matching/`, `eval/` | `matching.worker.run_matcher(pool, llm, photos, community, settings, stop)`; `matching.reindex.reindex(pool, llm) -> int`; `matching.evaluate.run_eval(path, llm, community) -> dict` |
| 4. Telegram | `lostfound/telegram/`, `tests/telegram/` | `telegram.bot.make_bot(settings)`; `telegram.webhook.router`; `telegram.notifier.run_notifier(pool, bot, community, settings, stop)`; `telegram.scheduler.run_scheduler(pool, tickets, stop)`; `telegram.channel.run_channel_consumer(pool, bot, tickets, photos, community, settings, stop)` |
| 5. App, Mini App, поставка | `lostfound/app.py`, `lostfound/cli.py`, `webapp/`, `Dockerfile`, `docker-compose.yml`, `.github/`, `README.md`, `tests/app/` | `app.create_app()`; CLI `lostfound migrate|serve|setup|reindex|eval|set-webhook` |

`stop` — `asyncio.Event`. Фоновые циклы завершаются, когда он установлен.

## Права: кто что вызывает

- Модель агента приёма сама вызывает только `get_ticket` по своим тикетам. Всё остальное — код.
- `create_ticket`, `edit_ticket`, `close_ticket`, `claim_match`, `respond_claim`, `share_contact` — только из обработчиков нажатий (бот или Mini App).
- Людям вне текущего диалога пишет только `telegram.notifier`, читая `outbox_messages`. Остальные кладут сообщения через `outbox.send_msg` в своей транзакции.
- `matches` создаёт matcher (состояния `rejected_rule`, `judged_no`, `notified`, `silent`). Все дальнейшие переходы — `TicketService`.
- `close_ticket` в той же транзакции переводит незавершённые пары в `void` и пишет `ticket.closed`.

## Подтверждение

`confirm_token = hmac_sha256(APP_SECRET, f"{draft_id}:{version}:{owner_tg_id}")`, hex. Mini App получает его в `IntakeReply.confirm_token`. Бот не кладёт токен в кнопку (лимит 64 байта): он пересчитывает его по нажавшему пользователю. Сохранить чужой или устаревший черновик нельзя.

## Кнопки бота (callback_data, ≤ 64 байта, UUID как 32 hex)

| Данные | Действие |
|---|---|
| `d:s:<draft>:<v>` / `d:f:<draft>:<v>` | «Сохранить» / «Исправить» |
| `m:c:<match>` | «Это моя» |
| `m:a:<match>` / `m:d:<match>` | «Поделиться контактом» / «Отклонить» |
| `t:r:<ticket>` → `t:R:<ticket>` | Нашедший отмечает передачу, владелец отдельно подтверждает получение |
| `t:y:<ticket>` / `t:n:<ticket>` | «Ещё ищу» / «Больше не ищу» |
| `t:x:<ticket>` | «Закрыть» |
| `p:<0/1>:<draft>:<v>` | галочка «Опубликовать в канале» |

Deep links из канала: `start=c_<ticket>` («Это моя» под находкой), `start=f_<ticket>` («Я нашёл» под потерей), `start=m_<match>` (открыть совпадение).

## Шаблоны `outbox_messages`

| `template` | `payload` | Кому |
|---|---|---|
| `match_card` | `match_id`, `card` (PublicCard), `post_url?` | потерявшему |
| `claim_card` | `match_id`, `card` (карточка потери) | нашедшему |
| `claim_declined`, `claim_expired` | `match_id` | потерявшему |
| `claim_reminder` | `match_id`, `card` | нашедшему |
| `claim_reset` | `match_id` | обоим |
| `ask_phone` | `match_id` | тому, у кого нет username |
| `contacts` | `match_id`, `username?`, `phone?`, `first_name?` | обоим |
| `still_looking` | `ticket_id`, `item` | владельцу |

Язык сообщения — `users.language_code`, если он есть в `community.languages`, иначе первый язык сообщества. Тексты на ru, kk, en — у части 4.

## HTTP API (часть 1, префикс `/api`)

Каждый запрос Mini App несёт заголовок `X-Telegram-Init-Data`. Сервер проверяет HMAC по токену бота и `auth_date` не старше 24 часов.

| Метод | Путь | Тело → ответ |
|---|---|---|
| GET | `/api/me` | → `{tg_id, username, language, community: {name, languages, categories, places}}` |
| GET | `/api/feed?kind=&before=&limit=&q=&offset=` | → `[PublicCard]` |
| GET | `/api/tickets` | → `MyTickets` |
| POST | `/api/drafts` | `{kind, text, place_text?, date_from?, date_to?, date_status?, publish_to_channel, photos: [base64]}` → `IntakeReply` (через `IntakeService.prepare_form`) |
| POST | `/api/drafts/{id}/save` | `{version, confirm_token}` → `IntakeReply` |
| POST | `/api/drafts/{id}/fix` | `{version}` → `IntakeReply` |
| POST | `/api/tickets/{id}/close` | `{reason, confirmed: true}` → `[Ticket]` |
| POST | `/api/tickets/{id}/still-looking` | `{yes}` → `Ticket` |
| POST | `/api/matches/{id}/claim` | → `{}` |
| POST | `/api/matches/{id}/respond` | `{accept}` → `{}` |
| GET | `/api/photos/{key}` | Оригинал доступен автору и администратору. Остальным доступно только опубликованное в канале фото открытой заявки со статусом `visible`, кроме `id_card` |
| POST | `/api/matches/{id}/dispute` | Владелец сообщает, что вещь не получена. Пара остаётся открытой |
| GET | `/api/admin/work?section=&q=&offset=` | Очередь `queue`, активные заявки `records`, хранение `desk`. До 40 строк и одна строка для проверки продолжения |
| GET | `/api/admin/tickets/{id}` | Оригинал и версия для проверки |
| POST | `/api/admin/tickets/{id}` | `{version, action, shelf?, previous_shelf?}`. Действия `visible`, `masked`, `hidden`, `receive`, `release` |
| GET | `/api/admin/access` | Назначенные администраторы, размер аудитории, канал |
| POST | `/api/admin/broadcast` | `{id, target, text, confirmed:true}`. UUID защищает от повторной отправки, получатели определяются сервером |
| GET | `/api/admin/stats?days=` | только `ADMIN_TG_IDS`, иначе 403 → тикеты, категории, по дням, воронка совпадений, возвраты, пользователи, очередь, сообщения, ошибки, `claim_rate` |
| GET | `/api/admin/logs?before=&action=&actor=&limit=` | только админ → записи `audit_log` по убыванию `id`; `action` — префикс (`ticket`, `match.claimed`) |

Все маршруты `/api/admin/` требуют Telegram ID из `ADMIN_TG_IDS`. Только конфигурация сервера меняет этот список.

Для `reason=returned` нужна одна связанная пара в состоянии `connected`. Отметка нашедшего или выдача из бюро записывает `handed_at` и ставит в очередь запрос владельцу. Только его подтверждение закрывает пару и обе заявки. Оспаривание записывает `disputed_at` и выводит запись в очередь. Кнопка бота для спора использует `m:n:<match>`.

`POST /telegram/webhook` — `telegram.webhook.router`, проверяет `X-Telegram-Bot-Api-Secret-Token`.

## Сопоставление

Как в architecture.md, раздел 6: `load → index → search (k из community) → orient → rules → judge → notify`. Тикет в `stale_check` ищется. Правила: даты интервалами (`found.date_to < lost.date_from` → нет, неизвестная дата не мешает), бренд/модель через `brand_synonyms`. Категорию правила не проверяют: маленькая модель часто ошибается в ней, а другой тип предмета отклоняет судья. День для квоты — в `community.timezone`. Тикет из канала без владельца: потеря без владельца уведомлений не получает; находка без владельца даёт потерявшему `match_card` с `post_url`, `claim_match` для такой пары недоступен.

## Тесты

- `uv run pytest -q` и `uv run ruff check` зелёные.
- Тесты с базой используют фикстуру `pool` и переменную `TEST_DATABASE_URL`. У каждой части свой контейнер: `docker run -d --rm --name lf-pg-<часть> -p 5543<часть>:5432 -e POSTGRES_PASSWORD=pg pgvector/pgvector:pg17`.
- Модели в тестах — фейки `LLMClient`. Живые вызовы Ollama — только в тестах с меткой `live` и переменной `LF_LIVE=1`.

## Журнал действий

Таблица `audit_log` заполняется триггерами Postgres на `tickets`, `matches`, `outbox_messages`, `users`, `event_deliveries` — любое изменение состояния попадает в журнал, каким бы кодом оно ни было сделано. Кто действовал, берётся из `set_config('lostfound.actor', '<tg_id>', true)` в той же транзакции (это делает `TicketService` для действий пользователя); пусто — система (matcher, планировщик, notifier). Действия: `ticket.created|edited|stale_check|open|closed`, `match.<state>`, `message.<status>`, `user.joined|unreachable`, `system.retry|dead`.
