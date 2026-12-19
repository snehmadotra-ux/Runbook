-- Coding Service schema (lives in its own isolated database: openhands_poc).

-- Strict 1:1 rule: PRIMARY KEY (user_id) guarantees one sandbox per user.
CREATE TABLE IF NOT EXISTS user_sandboxes (
    user_id         TEXT        PRIMARY KEY,
    org_id          TEXT        NOT NULL DEFAULT '',
    sandbox_id      TEXT        NOT NULL UNIQUE,
    backend         TEXT        NOT NULL,
    root_or_domain  TEXT        NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'ready',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_active_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE user_sandboxes ADD COLUMN IF NOT EXISTS org_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_user_sandboxes_org_id ON user_sandboxes (org_id);

-- Per-org and per-user limits (managed by org_admin / platform_admin).
CREATE TABLE IF NOT EXISTS user_limits (
    user_id         TEXT        PRIMARY KEY,
    org_id          TEXT        NOT NULL,
    max_sessions    INTEGER     NOT NULL DEFAULT 10,
    max_turns_day   INTEGER     NOT NULL DEFAULT 200,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_user_limits_org_id ON user_limits (org_id);

-- Session metadata (transcripts & events live in openhands_files via PostgresFileStore).
CREATE TABLE IF NOT EXISTS sessions (
    session_id      UUID        PRIMARY KEY,
    user_id         TEXT        NOT NULL REFERENCES user_sandboxes(user_id),
    org_id          TEXT        NOT NULL DEFAULT '',
    sandbox_id      TEXT        NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'idle',
    turn_count      INTEGER     NOT NULL DEFAULT 0,
    last_error      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS org_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions (user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_org_id ON sessions (org_id);

-- Audit trail for every org_admin / platform_admin write action.
CREATE TABLE IF NOT EXISTS admin_audit_log (
    id              BIGSERIAL   PRIMARY KEY,
    actor_user_id   TEXT        NOT NULL,
    actor_org_id    TEXT        NOT NULL,
    action          TEXT        NOT NULL,
    target_user_id  TEXT,
    target_org_id   TEXT,
    details         JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- OpenHands FileStore backing table (matches PostgresFileStore.SCHEMA_SQL).
CREATE TABLE IF NOT EXISTS openhands_files (
    session_id      TEXT        NOT NULL,
    path            TEXT        NOT NULL,
    content         BYTEA       NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, path)
);
