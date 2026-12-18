-- =============================================================================
-- ESQUEMA DE APLICACIÓN WEB, HILOS, ARTEFACTOS Y CHECKPOINTS HITL (`agent_app`)
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS agent_app;

-- 1. Usuarios autenticados y mapeo de permisos hacia ExecutionContext
CREATE TABLE IF NOT EXISTS agent_app.users (
    user_id               TEXT PRIMARY KEY,
    username              TEXT NOT NULL UNIQUE,
    password_hash         TEXT NOT NULL,
    display_name          TEXT NOT NULL,
    app_role              TEXT NOT NULL DEFAULT 'user' CHECK (app_role IN ('admin', 'user')),
    agent_role            TEXT NOT NULL DEFAULT 'support_agent',
    workspace_ids         TEXT[] NOT NULL DEFAULT ARRAY['support-ops']::text[],
    allow_drafts          BOOLEAN NOT NULL DEFAULT TRUE,
    allow_external_writes BOOLEAN NOT NULL DEFAULT FALSE,
    is_active             BOOLEAN NOT NULL DEFAULT TRUE,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_app_users_username
    ON agent_app.users (LOWER(username));

-- 2. Hilos de conversación (session_id se vincula 1:1 con agent_memory.conversations)
CREATE TABLE IF NOT EXISTS agent_app.threads (
    session_id   TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES agent_app.users(user_id) ON DELETE CASCADE,
    title        TEXT NOT NULL DEFAULT 'Nueva conversación',
    provider     TEXT NOT NULL DEFAULT 'GEMINI' CHECK (provider IN ('GEMINI', 'OPENAI', 'FAKE')),
    is_archived  BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_app_threads_user_active
    ON agent_app.threads (user_id, is_archived, updated_at DESC);

-- 3. Artefactos generados por turno (gráficos Plotly, reportes HTML, Excel)
CREATE TABLE IF NOT EXISTS agent_app.message_artifacts (
    artifact_id   TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL REFERENCES agent_app.threads(session_id) ON DELETE CASCADE,
    user_id       TEXT NOT NULL REFERENCES agent_app.users(user_id) ON DELETE CASCADE,
    run_id        TEXT NOT NULL,
    trace_id      TEXT,
    kind          TEXT NOT NULL CHECK (kind IN ('plotly_chart', 'html_report', 'excel')),
    title         TEXT NOT NULL DEFAULT '',
    file_path     TEXT NOT NULL,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_app_artifacts_session
    ON agent_app.message_artifacts (session_id, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_app_artifacts_run
    ON agent_app.message_artifacts (run_id);

CREATE INDEX IF NOT EXISTS idx_app_artifacts_user
    ON agent_app.message_artifacts (user_id, created_at DESC);

-- 4. Checkpoints transaccionales HITL (reemplaza JsonCheckpointStore en concurrencia)
CREATE TABLE IF NOT EXISTS agent_app.hitl_checkpoints (
    run_id             TEXT PRIMARY KEY,
    thread_id          TEXT NOT NULL,
    user_id            TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL,
    checkpoint_version INTEGER NOT NULL DEFAULT 1,
    state_json         JSONB NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_app_hitl_thread_status
    ON agent_app.hitl_checkpoints (thread_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_app_hitl_user
    ON agent_app.hitl_checkpoints (user_id, updated_at DESC);