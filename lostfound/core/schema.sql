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

-- A channel reply has a claimant but no lost ticket or matcher verdict.
CREATE TABLE IF NOT EXISTS post_claims (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    found_id       uuid NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    found_version  int NOT NULL,
    claimant_id    bigint NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    state          text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','declined','connected','expired')),
    created_at     timestamptz NOT NULL DEFAULT now(),
    reminded_at    timestamptz,
    UNIQUE (found_id, found_version, claimant_id)
);
CREATE INDEX IF NOT EXISTS pending_post_claims ON post_claims(created_at) WHERE state='pending';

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

-- Audit log for the admin screen. Triggers record every state change, whichever code path made it.
-- The acting user comes from `SELECT set_config('lostfound.actor', '<tg_id>', true)` in the same
-- transaction; NULL means the system (matcher, scheduler, notifier).
CREATE TABLE IF NOT EXISTS audit_log (
    id           bigserial PRIMARY KEY,
    at           timestamptz NOT NULL DEFAULT now(),
    actor_tg_id  bigint,
    action       text NOT NULL,
    entity_id    uuid,
    details      jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_log_action ON audit_log (action, id);
CREATE INDEX IF NOT EXISTS audit_log_at ON audit_log (at);

CREATE OR REPLACE FUNCTION lf_actor() RETURNS bigint LANGUAGE sql STABLE AS
$$ SELECT nullif(current_setting('lostfound.actor', true), '')::bigint $$;

CREATE OR REPLACE FUNCTION lf_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'tickets' THEN
        IF TG_OP = 'INSERT' THEN
            INSERT INTO audit_log (actor_tg_id, action, entity_id, details) VALUES (lf_actor(), 'ticket.created', NEW.id,
                jsonb_build_object('kind', NEW.kind, 'source', NEW.source, 'category', NEW.item_category,
                                   'item', NEW.item, 'owner', NEW.owner_tg_id));
        ELSIF NEW.status IS DISTINCT FROM OLD.status THEN
            INSERT INTO audit_log (actor_tg_id, action, entity_id, details) VALUES (lf_actor(), 'ticket.' || NEW.status, NEW.id,
                jsonb_build_object('from', OLD.status, 'reason', NEW.close_reason, 'kind', NEW.kind));
        ELSIF NEW.version IS DISTINCT FROM OLD.version THEN
            INSERT INTO audit_log (actor_tg_id, action, entity_id, details) VALUES (lf_actor(), 'ticket.edited', NEW.id,
                jsonb_build_object('version', NEW.version));
        END IF;
    ELSIF TG_TABLE_NAME = 'matches' THEN
        IF TG_OP = 'INSERT' OR NEW.state IS DISTINCT FROM OLD.state THEN
            INSERT INTO audit_log (actor_tg_id, action, entity_id, details) VALUES (lf_actor(), 'match.' || NEW.state, NEW.id,
                jsonb_build_object('lost_id', NEW.lost_id, 'found_id', NEW.found_id, 'reason', NEW.reason,
                                   'from', CASE WHEN TG_OP = 'UPDATE' THEN OLD.state END));
        END IF;
    ELSIF TG_TABLE_NAME = 'outbox_messages' THEN
        IF TG_OP = 'INSERT' OR NEW.status IS DISTINCT FROM OLD.status THEN
            INSERT INTO audit_log (actor_tg_id, action, details) VALUES (lf_actor(), 'message.' || NEW.status,
                jsonb_build_object('message_id', NEW.id, 'template', NEW.template, 'to', NEW.to_tg_id));
        END IF;
    ELSIF TG_TABLE_NAME = 'users' THEN
        IF TG_OP = 'INSERT' THEN
            INSERT INTO audit_log (actor_tg_id, action, details) VALUES (NEW.tg_id, 'user.joined',
                jsonb_build_object('username', NEW.username, 'language', NEW.language_code));
        ELSIF OLD.bot_reachable AND NOT NEW.bot_reachable THEN
            INSERT INTO audit_log (actor_tg_id, action, details) VALUES (NULL, 'user.unreachable',
                jsonb_build_object('tg_id', NEW.tg_id));
        END IF;
    ELSIF TG_TABLE_NAME = 'event_deliveries' THEN
        IF NEW.status = 'dead' AND OLD.status <> 'dead' THEN
            INSERT INTO audit_log (action, details) VALUES ('system.dead',
                jsonb_build_object('event_id', NEW.event_id, 'consumer', NEW.consumer, 'error', NEW.last_error));
        ELSIF NEW.last_error IS DISTINCT FROM OLD.last_error AND NEW.last_error IS NOT NULL THEN
            INSERT INTO audit_log (action, details) VALUES ('system.retry',
                jsonb_build_object('event_id', NEW.event_id, 'consumer', NEW.consumer, 'attempt', NEW.attempts,
                                   'error', NEW.last_error));
        END IF;
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE TRIGGER lf_audit AFTER INSERT OR UPDATE ON tickets FOR EACH ROW EXECUTE FUNCTION lf_audit();
CREATE OR REPLACE TRIGGER lf_audit AFTER INSERT OR UPDATE ON matches FOR EACH ROW EXECUTE FUNCTION lf_audit();
CREATE OR REPLACE TRIGGER lf_audit AFTER INSERT OR UPDATE ON outbox_messages FOR EACH ROW EXECUTE FUNCTION lf_audit();
CREATE OR REPLACE TRIGGER lf_audit AFTER INSERT OR UPDATE ON users FOR EACH ROW EXECUTE FUNCTION lf_audit();
CREATE OR REPLACE TRIGGER lf_audit AFTER UPDATE ON event_deliveries FOR EACH ROW EXECUTE FUNCTION lf_audit();

ALTER TABLE tickets ADD COLUMN IF NOT EXISTS moderation text NOT NULL DEFAULT 'visible'
    CHECK (moderation IN ('visible','pending','masked','hidden'));
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS shelf text;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS review_reason text;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS time_text text;
-- False for finds posted before this column: their finders were promised a say before contacts are shared.
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS contact_open boolean NOT NULL DEFAULT false;
ALTER TABLE matches ADD COLUMN IF NOT EXISTS handed_at timestamptz;
ALTER TABLE matches ADD COLUMN IF NOT EXISTS disputed_at timestamptz;
ALTER TABLE tickets DROP COLUMN IF EXISTS publish_to_channel;
CREATE INDEX IF NOT EXISTS matches_desk ON matches(found_id, state);
CREATE TABLE IF NOT EXISTS broadcasts (
    id uuid PRIMARY KEY,
    actor bigint NOT NULL,
    target text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY);
DO $$
BEGIN
    INSERT INTO schema_migrations VALUES ('moderation_and_receipts') ON CONFLICT DO NOTHING;
    IF FOUND THEN
        -- Bump the version and emit ticket.updated so the channel consumer takes existing posts down.
        WITH held AS (
            UPDATE tickets SET moderation='pending', version=version+1, updated_at=now()
            WHERE status <> 'closed' AND moderation='visible' AND cardinality(photo_keys)>0
            RETURNING id, version
        ), ev AS (
            INSERT INTO events (type, entity_id, version) SELECT 'ticket.updated', id, version FROM held
            ON CONFLICT DO NOTHING RETURNING id
        )
        INSERT INTO event_deliveries (event_id, consumer)
        SELECT ev.id, c FROM ev, unnest(ARRAY['matcher','channel']) AS c;
    END IF;
END $$;

ALTER TABLE post_claims ADD COLUMN IF NOT EXISTS match_id uuid REFERENCES matches(id);
ALTER TABLE post_claims ADD COLUMN IF NOT EXISTS handed_at timestamptz;
ALTER TABLE post_claims ADD COLUMN IF NOT EXISTS disputed_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS post_claim_pair ON post_claims(match_id) WHERE match_id IS NOT NULL;
