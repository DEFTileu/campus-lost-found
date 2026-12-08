-- Shared schema. Every package reads it; changes go through docs/CONTRACT.md.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS users (
    tg_id          bigint PRIMARY KEY,
    username       text,
    language_code  text,
    phone          text,                      -- only from Telegram request_contact of this user
    bot_reachable  boolean NOT NULL DEFAULT true,  -- false after a 403 from Telegram
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

-- Draft = what the student is confirming. The LangGraph checkpoint holds the dialog;
-- this row holds the exact version shown on the confirmation card.
CREATE TABLE IF NOT EXISTS drafts (
    id                  uuid PRIMARY KEY,
    owner_tg_id         bigint,
    version             int NOT NULL DEFAULT 1,
    body                jsonb NOT NULL,           -- lostfound.domain.Draft
    confirm_token_hash  text,                     -- sha256 of the token on the shown card
    ticket_id           uuid,                     -- set after commit (idempotency by draft id)
    expires_at          timestamptz NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS tickets (
    id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    version                 int NOT NULL DEFAULT 1,
    owner_tg_id             bigint,               -- NULL only when source = 'channel'
    source                  text NOT NULL CHECK (source IN ('bot','miniapp','channel')),
    kind                    text NOT NULL CHECK (kind IN ('lost','found')),
    status                  text NOT NULL DEFAULT 'open' CHECK (status IN ('open','stale_check','closed')),
    item                    text NOT NULL,
    item_category           text NOT NULL,
    attributes              jsonb NOT NULL DEFAULT '{}',
    place_text              text,
    date_from               date,
    date_to                 date,
    date_status             text NOT NULL DEFAULT 'unknown' CHECK (date_status IN ('exact','range','unknown')),
    original_text           text NOT NULL DEFAULT '',
    original_lang           text NOT NULL DEFAULT 'en',
    user_corrections        jsonb NOT NULL DEFAULT '{}',
    photo_keys              text[] NOT NULL DEFAULT '{}',
    photo_description       text,
    normalized_description  text,
    norm_status             text NOT NULL DEFAULT 'ok' CHECK (norm_status IN ('ok','pending')),
    photo_status            text NOT NULL DEFAULT 'none' CHECK (photo_status IN ('ok','pending','none')),
    publish_to_channel      boolean NOT NULL DEFAULT false,
    channel_message_id      bigint,
    external_ref            text UNIQUE,          -- channel post id for ingested posts
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    last_confirmed_at       timestamptz NOT NULL DEFAULT now(),
    stale_since             timestamptz,
    closed_at               timestamptz,
    close_reason            text CHECK (close_reason IN ('returned','owner_closed','expired')),
    CHECK (owner_tg_id IS NOT NULL OR source = 'channel')
);
CREATE INDEX IF NOT EXISTS tickets_owner_open ON tickets (owner_tg_id) WHERE status <> 'closed';
CREATE INDEX IF NOT EXISTS tickets_search ON tickets (kind, status);

-- One vector per ticket version and model. No fixed dimension: `reindex` rebuilds after a model change.
CREATE TABLE IF NOT EXISTS ticket_vectors (
    ticket_id  uuid PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE,
    version    int NOT NULL,
    model      text NOT NULL,
    embedding  vector NOT NULL
);

CREATE TABLE IF NOT EXISTS matches (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    lost_id         uuid NOT NULL REFERENCES tickets(id),
    found_id        uuid NOT NULL REFERENCES tickets(id),
    lost_version    int NOT NULL,
    found_version   int NOT NULL,
    state           text NOT NULL CHECK (state IN ('rejected_rule','judged_no','notified','silent','claimed',
                        'declined','accepted','connected','returned','expired','void')),
    reason          text,
    claimed_at      timestamptz,
    reminded_at     timestamptz,
    accepted_at     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (lost_id, found_id)
);

CREATE TABLE IF NOT EXISTS alert_quota (
    ticket_id  uuid NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    day        date NOT NULL,                     -- in community.timezone
    sent       int NOT NULL DEFAULT 0,
    PRIMARY KEY (ticket_id, day)
);

-- Transactional outbox: written in the same transaction as the ticket change.
CREATE TABLE IF NOT EXISTS events (
    id          bigserial PRIMARY KEY,
    type        text NOT NULL,                    -- ticket.created | ticket.updated | ticket.closed
    entity_id   uuid NOT NULL,
    version     int NOT NULL,
    payload     jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (type, entity_id, version)
);

-- One row per (event, consumer); consumers: matcher, channel.
CREATE TABLE IF NOT EXISTS event_deliveries (
    event_id      bigint NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    consumer      text NOT NULL,
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','dead')),
    attempts      int NOT NULL DEFAULT 0,
    available_at  timestamptz NOT NULL DEFAULT now(),
    last_error    text,
    PRIMARY KEY (event_id, consumer)
);
CREATE INDEX IF NOT EXISTS event_deliveries_due ON event_deliveries (consumer, status, available_at);

-- Messages to people outside the current dialog. Only lostfound.telegram.notifier sends them.
CREATE TABLE IF NOT EXISTS outbox_messages (
    id            bigserial PRIMARY KEY,
    dedupe_key    text NOT NULL UNIQUE,
    to_tg_id      bigint NOT NULL,
    template      text NOT NULL,
    payload       jsonb NOT NULL DEFAULT '{}',
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','unknown','blocked','failed')),
    attempts      int NOT NULL DEFAULT 0,
    available_at  timestamptz NOT NULL DEFAULT now(),
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox_messages (status, available_at);
