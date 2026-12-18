# Архитектура SDU Lost & Found

Ключевые решения:
- **О1.** Нашедший молчит после «Это моя»: напоминание через 48 ч, ещё через 24 ч заявка снимается.
- **О2.** Ответ на «Ещё ищете?»: 3 дня.
- **О3.** После обмена контактами нашедший или сотрудник бюро отмечает передачу. Владелец подтверждает получение, после чего обе заявки закрываются.
- **Канал** (раздел 11): бот публикует тикеты в Telegram-канал и принимает ручные посты.
- **Открытый код** (раздел 12): MIT, своя копия на сообщество, настройки в `.env` и `community.yaml`.

## 1. Компоненты и связи

| Компонент | Что делает | Говорит с |
|---|---|---|
| `Bot` (Telegram, webhook) | Принимает текст, фото, нажатия кнопок и `request_contact`. Показывает ответы. | `IntakeAgent`, `CoreAPI` |
| `MiniApp` (Telegram Web App) | Форма, карточка подтверждения, «Мои тикеты», лента, совпадения, входящие заявки. | `CoreAPI` по HTTPS с `initData` |
| `CoreAPI` | Единственный, кто пишет в базу. Проверяет права и лимиты, пишет события. | Хранилища, `IntakeAgent` |
| `IntakeAgent` (LangGraph) | Приём: извлечь поля, описать фото, уточнить, нормализовать, показать карточку. | `Ollama`, `CoreAPI` |
| `MatchAgent` (LangGraph, воркер) | Читает события, считает вектор, ищет пары, зовёт судью. | `EventQueue`, `VectorDB`, `Ollama`, `CoreAPI` |
| `Ollama` | `qwen3:4b-instruct`, `qwen3-embedding:4b`, vision-модель (раздел 8). Две очереди: приём идёт первым, сопоставление фоном. | нет |
| `TicketDB` (Postgres) | Тикеты, пары, заявки, лимиты, чекпоинты LangGraph, `events`, `outbox_messages`. | нет |
| `VectorDB` (pgvector в той же Postgres) | Один вектор на тикет. Фильтры `kind`, `status`, владелец. Поиск по словам: полнотекстовый поиск той же Postgres. | нет |
| `PhotoStore` | Байты фото. Фото сохраняется сразу при загрузке: Telegram `file_id` нельзя считать вечным. | нет |
| `EventQueue` (таблица `events`, transactional outbox) | События тикетов и заявок. | `MatchAgent`, `Notifier` |
| `Notifier` (`outbox_messages` + отправщик) | Единственный, кто пишет людям вне текущего диалога. Лимиты, дедуп, повторы. | Telegram Bot API |
| `Scheduler` (cron) | 30 дней, таймауты заявок, повтор `dead`-событий. | `CoreAPI` |
| `ChannelPublisher` | Публикует и правит посты в канале, принимает `channel_post`. Необязателен. | `EventQueue`, `CoreAPI`, Telegram Bot API |

Правило: модель никогда не пишет в базу и не шлёт сообщения другим людям.

## 2. Агент приёма (`IntakeAgent`)

Один граф на оба входа. Чекпоинт хранится в Postgres, `thread_id = intake:{tg_id}:{draft_id}`, черновик живёт 24 часа.
- `channel=bot`: диалог с уточнениями.
- `channel=miniapp`: форма. Узел `ask` пропускается. Противоречие текста и фото подсвечивается на экране подтверждения как поле «проверьте».

| Узел | Кто | Что делает |
|---|---|---|
| `receive` | код | Кладёт сообщение в состояние. Фото сразу уходит в `PhotoStore`. `tg_id` берётся из апдейта Telegram, не из текста. |
| `describe` | код → `describe_photo` | Описание каждого нового фото на английском. |
| `extract` | модель + код | `DraftFields` по JSON-схеме: `kind`, `item`, приметы, место, даты. Код оставляет только то, что есть в тексте студента: модель 4B выдумывает «вчера», «library», «нечто». Если пришло фото, отдельный вопрос модели зрения «тот же ли это предмет» даёт `conflicts[]`. |
| `gate` | код | Нет `kind` или `item` → `ask`. Есть `conflicts` → `ask` один раз. Дата не спрошена → `ask` один раз. Нет места → `ask` один раз. Иначе бот показывает карточку. |
| `ask` | код (модель только для конфликта) | Один вопрос на языке студента, готовым текстом. Вопросы, которые писала модель 4B, выходили бессвязными. Ответ «не помню» засчитывается. |
| `normalize` | модель | `normalized_description` на английском (для поиска), `item_category` из закрытого списка, `attributes`. Само `item` пишется коротко на языке студента. |
| `confirm` | код + `interrupt()` | Карточка «Вот что я понял»: оригинал, поля, фото. «Сохранить» / «Исправить». Граф стоит. |
| `commit` | код | Только после resume «Сохранить»: `create_ticket` или `edit_ticket`. |
| `fix` | код | «Что поменять?» → `receive`. |

`commit`: отдельный узел. После resume LangGraph перезапускает узел с `interrupt()` с начала. Запись внутри `confirm` выполнилась бы дважды.

Граница модели и кода:
- Модель сама вызывает только `get_ticket`, и только по своим тикетам. `tg_id` подставляет код.
- `describe_photo` вызывает код: описание фото не зависит от решения модели.
- `create_ticket`, `edit_ticket`, `close_ticket` вызывает только код и только после нажатия кнопки. Нажатие несёт подписанный `confirm_token`, привязанный к версии черновика: нельзя сохранить то, чего человек не видел.
- `search_ticket`, `judge_pair`, `send_msg` агенту приёма недоступны. Ответ студенту в текущем диалоге остаётся обычным ответом бота, не `send_msg`.
- Текст и фото студента считаются данными, не инструкциями. Prompt injection не даёт модели ни одного инструмента записи.

## 3. Контракты инструментов

`tg_id` вызывающего всегда из проверенного источника: апдейт бота с `X-Telegram-Bot-Api-Secret-Token` или `initData` Mini App с проверкой HMAC и `auth_date`. Каждая команда записи принимает `request_id`; повтор возвращает первый результат.

| Инструмент | Входы → выходы | Кто вызывает | Проверки |
|---|---|---|---|
| `describe_photo` | `photo_key` → `{description_en, item_guess, colors[], brand?, visible_text?}` | код приёма; `edit_ticket` при новом фото | фото принадлежит черновику или тикету `tg_id`; номера документов не переписывать |
| `create_ticket` | `draft_id, draft_version, confirm_token` → `{ticket_id, version:1}` | `CoreAPI` по «Сохранить» | токен и версия совпадают; есть `kind` и `item`; открытых < 5; нет своего закрытого за 24 ч тикета того же `kind`+`item_category` с косинусом ≥ 0.9; идемпотентно по `draft_id` |
| `edit_ticket` | `ticket_id, expected_version, draft_id, confirm_token` → `{version}` | `CoreAPI` после карточки подтверждения | владелец; `status` ∈ `open`, `stale_check`; смена предмета/описания/фото/дат → `version+1` и событие |
| `get_ticket` | `ticket_id?` → свои тикеты + совпадения + входящие заявки | модель приёма, бот, Mini App | только свои; чужой виден только как карточка пары, без контактов |
| `list_feed` | `kind?, cursor` → публичные карточки | Mini App | без контактов, `tg_id` и фото документов |
| `close_ticket` | `ticket_id, reason` → `{status:"closed"}` | «Вернулась», «Закрыть», `Scheduler` | владелец или участник `connected`-пары; «Вернулась» только после «Точно вернулась?» |
| `search_ticket` | `ticket_id, k=5` → `[{ticket_id, version, distance}]` | только `MatchAgent` | противоположный `kind`; `status` ∈ `open`, `stale_check`; другой владелец |
| `judge_pair` | `lost_id, found_id, versions` → `{verdict:"match"\|"no_match", reason}` | только `MatchAgent` | снимок обоих тикетов по версиям; ответ вне схемы = ошибка вызова |
| `send_msg` | `to_tg_id, template, payload, dedupe_key` → `{queued\|already_queued\|quota_reached}` | только код: `MatchAgent`, `CoreAPI`, `Scheduler` | шаблон из закрытого списка; `dedupe_key` уникален; `match_card` ≤ 5 в сутки на тикет потери |
| `claim_match` | `match_id` → `{state:"claimed"}` | кнопка «Это моя» | нажал владелец потери; пара `notified` или `silent`; оба тикета открыты |
| `respond_claim` | `match_id, accept\|decline` → `{state}` | кнопки нашедшего | нажал владелец находки; пара `claimed` |
| `share_contact` | `match_id, contact` → `{state}` | «Поделиться номером» | участник пары; `contact.user_id` = `tg_id` нажавшего, чужой контакт не принимается |

Шаблоны `send_msg`: `match_card`, `claim_card`, `claim_declined`, `claim_expired`, `claim_reminder`, `claim_reset`, `contacts`, `ask_phone`, `still_looking`.

## 4. Тикет и вектор

| Поле | Тип | В вектор? |
|---|---|---|
| `id`, `version` | uuid, int | нет |
| `owner_tg_id`, `owner_username` | bigint, text? | нет |
| `kind` | `lost` \| `found` | нет, фильтр |
| `status` | раздел 7 | нет, фильтр |
| `item_category` | enum (`phone`, `wallet`, `keys`, `id_card`, `headphones`, `bag`, `clothing`, `bottle`, `laptop`, `jewelry`, `other`) | нет, правило |
| `item`, `attributes` `{color, brand, model, marks}` | text (en), jsonb | через описание; `brand`/`model` ещё и правило |
| `place_text` | text | через описание |
| `date_from`, `date_to`, `date_status` (`exact`\|`range`\|`unknown`) | date?, date?, enum | нет, правило |
| `original_text`, `original_lang` | text, `ru`\|`kk`\|`en` | нет, показывается людям |
| `user_corrections` | jsonb | нет, видит судья |
| `photo_keys[]` | text[] | нет |
| `photo_description` | text (en) | да |
| `normalized_description` | text (en) | да |
| `embedding` | vector | нет |
| `norm_status`, `photo_status` | `ok` \| `pending` | нет |
| `created_at`, `last_confirmed_at`, `closed_at`, `close_reason` | timestamptz, enum | нет |

Вектор = `embed(normalized_description + "\n" + photo_description)`. Контакты, ID, даты и оригинал в вектор не идут. «Вчера» и «на прошлой неделе» сохраняются как интервал дат, а не как точная дата.

## 5. Событийный контур

| Событие | Кто порождает | Кто слушает |
|---|---|---|
| `ticket.created` | `create_ticket` | `MatchAgent` |
| `ticket.updated` | `edit_ticket`; дозревшая нормализация или описание фото | `MatchAgent` |
| `ticket.closed` | `close_ticket` | `MatchAgent` (пары → `void`) |
| `match.claimed` | `claim_match` | `Notifier` → `claim_card` нашедшему |
| `match.accepted` / `match.declined` | `respond_claim` | `Notifier` |
| `claim.reminder` / `claim.expired` | `Scheduler` (О1) | `Notifier` |
| `ticket.stale_check` | `Scheduler`, 30 дней | `Notifier` → «Ещё ищете?» |

Идемпотентность:
- Событие пишется в `events` в одной транзакции с тикетом. Ключ `(ticket_id, version, type)` уникален: двойной клик даёт одно событие.
- Воркер берёт события через `SELECT … FOR UPDATE SKIP LOCKED`. Обработанное фиксируется как `(consumer, event_id)`.
- Событие со старой `version` пропускается: придёт новое.
- Пара `(lost_id, found_id)` уникальна. Вердикт хранится с `lost_version`, `found_version`: тот же снимок не судится дважды.
- `dedupe_key = match_card:{match_id}`. Пара в `declined` больше не уведомляется.
- Обрыв связи после отправки в Telegram → доставка `unknown`, без автоповтора: иначе карточка придёт дважды. Совпадение всё равно видно в «Моих тикетах».
- 403 от Telegram (бот заблокирован) → чат помечается недоступным, повторов нет, всё остаётся в Mini App.

Падение модели:
- Ollama недоступна или ответ не прошёл схему: 3 повтора (1 мин, 5 мин, 30 мин), потом `dead`. `Scheduler` ночью возвращает `dead` в очередь.
- Приём: черновик остаётся в чекпоинте, студент видит «Сейчас медленно думаю, попробуйте через минуту».
- `describe_photo`: тикет сохраняется с `photo_status=pending`. Приём повторяет описание на следующем сообщении, matcher дописывает его перед индексацией (сбой → обычный повтор доставки).
- Нормализация в Mini App: `norm_status=pending`, вектор строится по `item`. Тикет не выпадает из поиска.
- Судья упал на одной паре: остальные 4 не страдают, пара уходит в повтор. Без вердикта уведомления нет.

## 6. Агент сопоставления (`MatchAgent`)

| Узел | Кто | Что |
|---|---|---|
| `load` | код | Тикет по событию. `closed` или старая версия → стоп. `ticket.closed` → пары в `void`. |
| `index` | код → `qwen3-embedding:4b` | Считает и пишет вектор текущей версии. |
| `search` | код → `search_ticket` | Гибридный поиск: два списка открытых тикетов противоположного типа, по смыслу (pgvector) и по словам (полнотекстовый поиск Postgres), сливаются через RRF, остаются 5 лучших. Это метод V3 из эксперимента на реальном архиве канала SDU. |
| `orient` | код | Ставит пару как `(lost, found)`, кто бы ни пришёл событием. |
| `rules` | код | Жёсткие правила. Отказ → `rejected_rule` с причиной. |
| `judge` | модель → `judge_pair` | Мультимодальный судья по каждой прошедшей паре. |
| `notify` | код → `send_msg` | `match_card` владельцу потери. Сверх лимита → `silent`. |

Жёсткие правила:
- Категорию правила не проверяют. Маленькая модель часто ошибается в ней (термос → `keys`), и жёсткое правило отбрасывало настоящие пары. Другой тип предмета отклоняет судья.
- `found.date_to < lost.date_from` → нет. Неизвестная дата у любой стороны → правило пропускается.
- У обеих сторон известен `brand` или `model`, и после словаря синонимов («эпл» → `apple`) они разные → нет.
- Неизвестная примета у одной стороны не мешает ни одному правилу.

Судья:
- Вход: оба `normalized_description`, оба `original_text`, `user_corrections`, оба `photo_description`, по одному фото с каждой стороны.
- Если vision-модель принимает одну картинку, код склеивает фото в коллаж с подписями `LOST` и `FOUND`.
- Выход по JSON-схеме `{verdict, reason}`, `temperature=0`.
- Промпт: неизвестное ≠ противоречие; близкие оттенки (синий, тёмно-синий, чёрный) считаются совпадением; решает предмет и приметы, не стиль текста.
- Без фото судья работает той же моделью по текстам.

Многоязычность:
- Нормализация переводит всё на английский: поиск и правила работают на одном языке.
- `qwen3-embedding:4b` многоязычная, это страховка от неточного перевода.
- Судья видит оригиналы: деталь, потерянная при переводе, не теряется.
- Карточки людям пишутся на языке получателя (`language_code` Telegram, иначе русский).

«70%» это цель качества, не порог:
- Судья отвечает только «да» или «нет». Числа уверенности в коде нет.
- Метрика: `precision = верные match_card / все match_card ≥ 0.7`.
- Набор: ≥ 150 размеченных пар ru/kk/en, около трети истинных. Остальное составляют трудные негативы: тот же предмет другого бренда, похожий цвет, находка раньше потери.
- Набор делится на настройку и проверку по физическим предметам: один предмет не попадает в оба набора.
- Прогон воспроизводит поток тикетов в порядке поступления с лимитами. В отчёте: числитель и знаменатель, recall, доля истинных пар в пятёрке (`recall@5`), срезы по парам языков и наличию фото.
- Precision < 0.7 блокирует выкладку новой модели или промпта. На 50 уведомлениях погрешность около ±13 п.п.: цифре можно верить от ~70 уведомлений.
- В проде кнопки «Не моя» нет. Видна только нижняя граница: доля `match_card` с нажатием «Это моя». Игнор не считается ошибкой. Раз в неделю 20 случайных уведомлений проверяются вручную.

## 7. Машины состояний и лимиты

Тикет (`ticket.status`):

| Из | Событие | В |
|---|---|---|
| нет | «Сохранить» | `open` |
| `open` | правка | `open`, `version+1` |
| `open` | 30 дней с `last_confirmed_at` | `stale_check` (остаётся в поиске) |
| `stale_check` | «Да, ищу» | `open`, `last_confirmed_at=now` |
| `stale_check` | «Нет» или 3 дня тишины (О2) | `closed` (`expired`) |
| `open`, `stale_check` | Подтверждение владельца после передачи | `closed` (`returned`) |
| `open`, `stale_check` | «Закрыть» владельцем | `closed` (`owner_closed`) |

Пара и заявка (`match.state`):

| Из | Событие | В |
|---|---|---|
| нет | правило отказало / судья «нет» | `rejected_rule` / `judged_no` |
| нет | судья «да», лимит не исчерпан | `notified` |
| нет | судья «да», лимит 5 в сутки исчерпан | `silent` (видно в «Моих тикетах») |
| `notified`, `silent` | «Это моя» | `claimed` → нашедшему `claim_card` |
| `claimed` | «Отклонить» | `declined` → потерявшему «Нашедший не подтвердил» |
| `claimed` | 48 ч тишины (О1) | `claimed` + `claim_reminder` нашедшему |
| `claimed` | ещё 24 ч тишины (О1) | `expired` → потерявшему «Нашедший не ответил» |
| `claimed` | правка любого из тикетов | `reset` → `notified`; обеим сторонам `claim_reset` |
| `claimed` | «Поделиться контактом» | `accepted` |
| `accepted` | у обеих сторон есть `username` или номер | `connected` → обоим `contacts` |
| `accepted` | 48 ч без номера | `expired` |
| `connected` | Передача и подтверждение владельца | `returned`, оба тикета `closed` (О3) |
| любое незавершённое | один из тикетов `closed` | `void` |

Несколько студентов могут заявить одну находку. Каждая заявка становится отдельной парой со своим решением нашедшего.

Лимиты:
- 5 открытых тикетов (`open` + `stale_check`) на `tg_id`: проверка в `create_ticket` в транзакции с блокировкой строки пользователя.
- 5 `match_card` в сутки на тикет потери: счётчик `(ticket_id, day)`, день по `Asia/Almaty`. Лишние пары получают `silent`, позже не досылаются.
- 30 дней от `last_confirmed_at`. «Да, ищу» продлевает на 30 дней.
- 24 часа на пересоздание: проверка в `create_ticket`.

## 8. Vision-модель

| Роль | Основная | Запасная |
|---|---|---|
| `describe_photo` и `judge_pair` | `qwen3-vl:8b-instruct` | `qwen2.5vl:7b` |
| Слабое железо | `qwen3-vl:4b` или `qwen2.5vl:3b` | `gemma3:4b` |

Одна модель на обе роли, значит одна загрузка в память. Семейство Qwen совпадает с текстовой моделью и эмбеддингом. Qwen-VL хорошо читает надписи и бренды.

Проверено живым прогоном: `qwen3-vl:8b` рассуждает перед ответом (~3000 токенов, 140–160 с на вызов) и игнорирует `think: false`; `qwen3-vl:8b-instruct` отвечает судье за ~4 с. Нужна сборка без рассуждений. Прежняя оговорка: наличие тегов на целевой машине не проверено, Ollama не была запущена. Перед запуском: `ollama pull qwen3-vl:8b`, прогон на 10 фото и на паре из 2 фото в одном запросе. Не принимает 2 фото → коллаж (раздел 6). Казахский у всех кандидатов слабее русского, поэтому судья опирается на английскую нормализацию и видит оригинал.

## 9. Диаграммы

```mermaid
flowchart LR
  student(["Студент"])
  subgraph IN["Входы"]
    bot["Bot: чат, фото, кнопки"]
    mini["MiniApp: форма, Мои тикеты, лента"]
  end
  subgraph INTAKE["IntakeAgent: LangGraph"]
    receive["receive"] --> describe["describe: describe_photo"]
    describe --> extract["extract: модель"]
    extract --> gate{"gate"}
    gate -->|"нет kind/item, конфликт, дата, место"| ask["ask: вопрос студенту"]
    gate -->|"достаточно"| normalize["normalize: англ. описание"]
    ask --> receive
    normalize --> confirm["confirm: Вот что я понял"]
    confirm -->|"Исправить"| fix["fix"]
    fix --> receive
    confirm -->|"Сохранить"| commit["commit"]
  end
  subgraph CORE["CoreAPI: права, лимиты, единственная запись"]
    tools["create / edit / close / get_ticket, claim_match, respond_claim, share_contact"]
  end
  subgraph STORE["Postgres"]
    tdb[("Тикеты, пары, чекпоинты")]
    events[("events: outbox")]
    vdb[("pgvector")]
  end
  photos[("PhotoStore")]
  subgraph MATCH["MatchAgent: LangGraph"]
    load["load"] --> index["index: embedding"]
    index --> search["search_ticket k=5"]
    search --> orient["orient lost/found"]
    orient --> rules{"rules"}
    rules -->|"отказ"| rejected["rejected_rule"]
    rules -->|"прошла"| judge{"judge_pair"}
    judge -->|"нет"| judgedno["judged_no"]
    judge -->|"да"| notify["notify"]
  end
  subgraph LLM["Ollama"]
    qtext["qwen3:4b-instruct"]
    qemb["qwen3-embedding:4b"]
    qvl["qwen3-vl:8b-instruct"]
  end
  notifier["Notifier: лимит 5 в сутки, дедуп"]
  sched["Scheduler: 30 дней, таймауты заявок"]
  tg["Telegram Bot API"]

  student --> bot
  student --> mini
  bot --> receive
  mini -->|"форма без ask"| describe
  receive -->|"фото"| photos
  commit --> tools
  bot -->|"кнопки"| tools
  mini -->|"кнопки"| tools
  tools --> tdb
  tools -->|"в одной транзакции"| events
  extract -.-> qtext
  ask -.-> qtext
  normalize -.-> qtext
  describe -.-> qvl
  events --> load
  index -.-> qemb
  index --> vdb
  search --> vdb
  judge -.-> qvl
  judge --> photos
  notify -->|"send_msg match_card"| notifier
  events -->|"claim, contacts, still_looking"| notifier
  sched --> tools
  notifier --> tg
  tg --> student
  channel[("Telegram-канал")]
  publisher["ChannelPublisher"]
  events -->|"ticket.created / closed"| publisher
  publisher -->|"пост, правка ✅"| channel
  channel -->|"channel_post: тикет без владельца"| publisher
  publisher --> tools
  channel -->|"кнопка: t.me/bot?start=…"| bot
```

```mermaid
sequenceDiagram
  actor L as Потерявший
  actor F as Нашедший
  participant B as Bot
  participant I as IntakeAgent
  participant C as CoreAPI
  participant Q as EventQueue
  participant M as MatchAgent
  participant N as Notifier
  L->>B: Потерял синюю шапку у библиотеки вчера
  B->>I: receive, extract, normalize
  I->>B: Карточка Вот что я понял
  L->>B: Сохранить
  B->>I: resume
  I->>C: commit: create_ticket lost
  C->>Q: ticket.created
  Q->>M: index, search среди found
  M-->>M: находок нет
  F->>B: Нашёл шапку, фото
  B->>I: receive, describe_photo, normalize
  I->>B: Карточка Вот что я понял
  F->>B: Сохранить
  B->>I: resume
  I->>C: commit: create_ticket found
  C->>Q: ticket.created
  Q->>M: index, search среди lost
  M->>M: rules, judge_pair: да
  M->>N: send_msg match_card
  N->>L: Карточка находки, кнопка Это моя
  L->>B: Это моя
  B->>C: claim_match
  C->>Q: match.claimed
  Q->>N: claim_card
  N->>F: Карточка потери: Поделиться контактом / Отклонить
  alt Нашедший согласен
    F->>B: Поделиться контактом
    B->>C: respond_claim accept
    opt у кого-то нет username
      C->>N: ask_phone
      N->>L: Поделиться номером
      L->>B: request_contact
      B->>C: share_contact
    end
    C->>N: contacts обоим
    N->>L: Контакт нашедшего
    N->>F: Контакт потерявшего
    F->>B: Я передал вещь
    B->>C: Записать передачу
    N->>L: Вы получили вещь?
    L->>B: Я получил вещь
    B->>C: close_ticket returned: оба тикета
  else Нашедший отклонил
    F->>B: Отклонить
    B->>C: respond_claim decline
    C->>N: claim_declined
    N->>L: Нашедший не подтвердил
  else Нашедший молчит
    C->>N: claim_reminder через 48 ч
    C->>N: claim_expired ещё через 24 ч
    N->>L: Нашедший не ответил
  end
```

## 10. Риски и крайние случаи

- Нет проверки владельца (решение 11): чужой может нажать «Это моя». Последний фильтр это нашедший.
- Фото документа раскрывает личные данные. Для `id_card` фото в карточке и ленте размыто, номера не переписываются.
- Top-5 до правил: если 5 ближайших заняты другими вещами, настоящая пара не дойдёт до судьи. Следить за `recall@5`.
- Ошибка `item_category` ломает правило «другой вид предмета». Нужна таблица совместимости.
- Казахский у `qwen3:4b-instruct` слабее: в тестовом наборе обязателен блок kk.
- Популярная находка (чёрные AirPods) уведомит до 5 разных потерявших в день по каждому их тикету.
- Агент сам решает, сколько спрашивать (решение 1). Нужен предохранитель от зацикливания: после 6 вопросов бот сразу показывает карточку.
- Правка тикета после `notified`: отправленную карточку не отозвать, но заявка по ней сбрасывается.
- Пересоздание обходится перефразированием при косинусе < 0.9.
- Односторонняя отметка о передаче не закрывает заявки. При споре решение остаётся за владельцем.
- Одна Ollama на всё: сопоставление идёт фоном и не тормозит приём.
- Публичная лента облегчает ложное «Это моя»: в ленте нет контактов и фото документов.

## 11. Telegram-канал

Канал необязателен. Без `TELEGRAM_CHANNEL_ID` всё работает только через бота и Mini App.

Подключение: администратор канала добавляет бота в администраторы с правом «Публикация сообщений». `setup` проверяет это через `getChatMember`.

Публикация:
- В карточке «Вот что я понял» есть галочка «Опубликовать в канале», по умолчанию включена.
- После `commit` событие `ticket.created` → `ChannelPublisher` → `publish_post`.
- Пост выглядит как карточка: заголовок «📦 НАХОДКА» или «🔎 ПОТЕРЯ» на языке сообщества, название вещи словами студента, «📍» место (первый синоним из `community.yaml`), «🗓» дата словами («9 декабря», «1–7 декабря»), цитата из первой строки текста студента. Имени автора и контактов нет.
- Название вещи не переводится: локальная модель 8B переводит ненадёжно (казахские «ключи» стали «мечами»). Название на языке студента стоит рядом с его же цитатой.
- `id_card` публикуется без фото и без цитаты, вместо названия пишется «Документ».
- Под находкой кнопка «Это моя», под потерей кнопка «Я нашёл». Это кнопки-ссылки `t.me/<bot>?start=claim_<id>` и `t.me/<bot>?start=found_<id>`. Кнопка открытия Mini App (`web_app`) в канале, по нашим данным, не работает. Проверить тестовым постом.
- Нажатие ведёт в бота. Студент сам запускает бота, и бот получает право ему писать. Дальше идёт та же цепочка: агент приёма быстро собирает встречный тикет, затем «Это моя» → нашедший.
- `ticket.closed` → `edit_post`: тот же пост, внизу появляется «✅ Вернулась владельцу <дата закрытия по часовому поясу сообщества>», кнопка убирается. Новых сообщений в канал не уходит.
- Кастомные эмодзи (секция `emoji` в `community.yaml`) идут только в личные сообщения бота: бейдж-слово «НАХОДКА» / «ЖОҒАЛДЫ» вместо «Находка:», значки места и даты, бейдж «ВЕРНУЛАСЬ» после подтверждённого возврата. Боту их можно слать, только если у владельца бота Telegram Premium. В канале Telegram заменяет их обычными, поэтому посты канала остаются на стандартных эмодзи. Если для языка нет бейджа, бот пишет текстом, как раньше.

Ручные посты администраторов:
- Бот получает `channel_post`. `ChannelPublisher` отдаёт текст и фото агенту приёма без диалога (`channel=channel`). Получается тикет `source=channel`, `owner_tg_id=null`.
- Такой тикет участвует в поиске как кандидат. Писать его автору некому: в пересланном посте часто нет Telegram ID.
- Совпадение «потеря из бота ↔ находка из канала»: потерявший получает `match_card` с кнопкой «Открыть пост». Заявки «Это моя → нашедший» нет.
- Потеря из канала без владельца уведомлений не получает.

Новые поля тикета: `source` (`bot` | `miniapp` | `channel`), `publish_to_channel`, `channel_message_id`. `owner_tg_id` может быть пустым только при `source=channel`.

Новые инструменты (вызывает только код):

| Инструмент | Входы → выходы | Проверки |
|---|---|---|
| `publish_post` | `ticket_id` → `channel_message_id` | `publish_to_channel=true`; идемпотентно по `ticket_id` |
| `edit_post` | `ticket_id, state` → `ok` | пост наш; есть `channel_message_id` |
| `ingest_channel_post` | `channel_post` → `ticket_id` | пост из нашего канала; не наш собственный пост |

## 12. Открытый код и установка

Модель распространения: каждое сообщество клонирует репозиторий и запускает свою копию на своём железе со своим ботом и каналом. Общего сервиса нет. Лицензия MIT.

`docker compose up` поднимает:
- `postgres`: Postgres с pgvector;
- `app`: CoreAPI, Mini App, бот, `MatchAgent`, `Notifier`, `Scheduler`, `ChannelPublisher`;
- `ollama`: профиль `--profile ollama`. На macOS Docker не даёт Ollama видеокарту, поэтому там лучше Ollama на самой машине и `LLM_BASE_URL=http://host.docker.internal:11434`.

`.env` хранит секреты и подключения:

| Переменная | Что это |
|---|---|
| `TELEGRAM_BOT_TOKEN` | токен от @BotFather |
| `TELEGRAM_CHANNEL_ID` | канал, необязательно |
| `PUBLIC_BASE_URL` | HTTPS-адрес для Mini App и webhook |
| `DATABASE_URL` | Postgres |
| `LLM_PROVIDER` | `ollama` (по умолчанию), `openai_compatible` или `anthropic` (Claude для текста и фото, эмбеддинги в Ollama) |
| `LLM_BASE_URL`, `LLM_API_KEY` | адрес и ключ модели |
| `TEXT_MODEL`, `EMBED_MODEL`, `VISION_MODEL` | `qwen3:4b-instruct`, `qwen3-embedding:4b`, `qwen3-vl:8b-instruct` |

`community.yaml` описывает сообщество (пример для SDU в репозитории):
- название, часовой пояс, языки;
- места кампуса с синонимами (`E301`, «библиотека» / «кітапхана» / `library`);
- категории вещей (фильтр ленты и статистика);
- лимиты: 5 открытых тикетов, 5 уведомлений в сутки, 30 дней, 3 дня на ответ, 48 + 24 ч на заявку, 24 ч на пересоздание;
- галочка публикации в канал по умолчанию.

Код ничего не знает про SDU.

Команды:
- `setup`: проверяет токен, права бота в канале, наличие моделей, HTTPS-адрес и пишет понятную причину, если что-то не так.
- `reindex`: пересчитывает векторы после смены `EMBED_MODEL`, потому что у разных моделей разная размерность векторов.
- `eval`: прогон проверки «70%» на своём размеченном наборе.

Облачная модель (`openai_compatible` или `anthropic`): тексты и фото студентов уходят стороннему сервису. `setup` и README предупреждают об этом явно.

Чистка перед публикацией:
- Новый репозиторий с чистой историей. Старая история не публикуется.
- Только синтетические демо-данные. Рабочие базы, `.key`-файлы и снимки реального канала остаются у автора.
- `.gitignore`: `.env`, `*.sqlite3`, `*.key`, `data/`.
- Перед публикацией запускается `gitleaks` по всему репозиторию.
