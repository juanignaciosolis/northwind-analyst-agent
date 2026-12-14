-- =============================================================================
-- ESQUEMAS DE OBSERVABILIDAD (FAIL-OPEN) Y AUDITORÍA DE GOBIERNO (APPEND-ONLY)
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS agent_observability;
CREATE SCHEMA IF NOT EXISTS agent_audit;

-- =============================================================================
-- 1. PLANO DE OBSERVABILIDAD Y DIAGNÓSTICO (`agent_observability`)
-- =============================================================================

CREATE TABLE IF NOT EXISTS agent_observability.traces (
    trace_id            TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    session_id          TEXT NOT NULL,
    user_id             TEXT NOT NULL DEFAULT '',
    started_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at            TIMESTAMPTZ,
    active_duration_ms  DOUBLE PRECISION,
    human_wait_ms       DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    stop_reason         TEXT,
    status              TEXT NOT NULL DEFAULT 'running',
    total_input_tokens  INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd  NUMERIC(14, 8),
    provider            TEXT,
    model_name          TEXT,
    prompt_version      TEXT NOT NULL DEFAULT '',
    policy_version      TEXT NOT NULL DEFAULT '',
    code_version        TEXT NOT NULL DEFAULT '',
    environment         TEXT NOT NULL DEFAULT 'development',
    metadata_json       JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_obs_traces_run_id
    ON agent_observability.traces (run_id);

CREATE INDEX IF NOT EXISTS idx_obs_traces_session_id
    ON agent_observability.traces (session_id, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_obs_traces_started_at
    ON agent_observability.traces (started_at DESC);

CREATE TABLE IF NOT EXISTS agent_observability.spans (
    span_id         TEXT PRIMARY KEY,
    trace_id        TEXT NOT NULL REFERENCES agent_observability.traces(trace_id) ON DELETE CASCADE,
    parent_span_id  TEXT REFERENCES agent_observability.spans(span_id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    span_type       TEXT NOT NULL CHECK (
        span_type IN (
            'agent_run',
            'step',
            'context',
            'llm_generation',
            'sql_query',
            'skill',
            'memory',
            'artifact',
            'tool',
            'guardrail',
            'hitl',
            'final_answer'
        )
    ),
    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at        TIMESTAMPTZ,
    duration_ms     DOUBLE PRECISION,
    status          TEXT NOT NULL DEFAULT 'ok',
    provider        TEXT,
    model_name      TEXT,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    cost_usd        NUMERIC(14, 8),
    attributes_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_message   TEXT
);

CREATE INDEX IF NOT EXISTS idx_obs_spans_trace_id
    ON agent_observability.spans (trace_id, started_at ASC);

CREATE INDEX IF NOT EXISTS idx_obs_spans_parent_id
    ON agent_observability.spans (parent_span_id);

CREATE INDEX IF NOT EXISTS idx_obs_spans_type
    ON agent_observability.spans (span_type, started_at DESC);

CREATE TABLE IF NOT EXISTS agent_observability.scores (
    score_id      BIGSERIAL PRIMARY KEY,
    trace_id      TEXT REFERENCES agent_observability.traces(trace_id) ON DELETE CASCADE,
    run_id        TEXT NOT NULL,
    name          TEXT NOT NULL,
    value_numeric DOUBLE PRECISION,
    value_label   TEXT,
    source        TEXT NOT NULL DEFAULT 'runtime_rule' CHECK (
        source IN ('runtime_rule', 'pytest_eval', 'human_feedback', 'llm_judge')
    ),
    comment       TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_obs_scores_run_id
    ON agent_observability.scores (run_id);

CREATE INDEX IF NOT EXISTS idx_obs_scores_trace_id
    ON agent_observability.scores (trace_id);

CREATE INDEX IF NOT EXISTS idx_obs_scores_name_created
    ON agent_observability.scores (name, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_observability.eval_runs (
    eval_run_id         TEXT PRIMARY KEY,
    dataset_version     TEXT NOT NULL,
    commit_sha          TEXT NOT NULL DEFAULT '',
    prompt_version      TEXT NOT NULL DEFAULT '',
    policy_version      TEXT NOT NULL DEFAULT '',
    model_name          TEXT NOT NULL DEFAULT '',
    total_cases         INTEGER NOT NULL DEFAULT 0,
    evaluated_cases     INTEGER NOT NULL DEFAULT 0,
    passed_cases        INTEGER NOT NULL DEFAULT 0,
    critical_violations INTEGER NOT NULL DEFAULT 0,
    passed_gate         BOOLEAN NOT NULL DEFAULT FALSE,
    summary_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_obs_eval_runs_created_at
    ON agent_observability.eval_runs (created_at DESC);

CREATE TABLE IF NOT EXISTS agent_observability.model_pricing (
    pricing_id             BIGSERIAL PRIMARY KEY,
    provider               TEXT NOT NULL,
    model_name             TEXT NOT NULL,
    input_usd_per_million  NUMERIC(12, 6) NOT NULL CHECK (input_usd_per_million >= 0),
    output_usd_per_million NUMERIC(12, 6) NOT NULL CHECK (output_usd_per_million >= 0),
    effective_from         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    active                 BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS idx_obs_model_pricing_lookup
    ON agent_observability.model_pricing (UPPER(provider), LOWER(model_name), active, effective_from DESC);

-- Tarifas iniciales alineadas con src/settings.py (idempotentes)
INSERT INTO agent_observability.model_pricing (provider, model_name, input_usd_per_million, output_usd_per_million)
SELECT 'GEMINI', 'gemini-3.1-flash-lite', 0.250000, 1.500000
WHERE NOT EXISTS (
    SELECT 1 FROM agent_observability.model_pricing
    WHERE UPPER(provider) = 'GEMINI' AND LOWER(model_name) = 'gemini-3.1-flash-lite' AND active = TRUE
);

INSERT INTO agent_observability.model_pricing (provider, model_name, input_usd_per_million, output_usd_per_million)
SELECT 'OPENAI', 'gpt-4o-mini', 0.150000, 0.600000
WHERE NOT EXISTS (
    SELECT 1 FROM agent_observability.model_pricing
    WHERE UPPER(provider) = 'OPENAI' AND LOWER(model_name) = 'gpt-4o-mini' AND active = TRUE
);

-- =============================================================================
-- 2. PLANO DE AUDITORÍA DE GOBIERNO (`agent_audit` — APPEND-ONLY)
-- =============================================================================

CREATE TABLE IF NOT EXISTS agent_audit.audit_events (
    audit_id        BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id          TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    trace_id        TEXT,
    actor           TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    tool_name       TEXT,
    action_id       TEXT,
    action_version  INTEGER,
    args_hash       TEXT,
    idempotency_key TEXT,
    decision        TEXT,
    risk_level      TEXT,
    outcome         TEXT NOT NULL,
    details_json    JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_audit_events_run_id
    ON agent_audit.audit_events (run_id, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_audit_events_session_id
    ON agent_audit.audit_events (session_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_events_type_created
    ON agent_audit.audit_events (event_type, created_at DESC);

-- =============================================================================
-- 3. VISTAS SQL PARA FASTAPI Y STREAMLIT
-- =============================================================================

CREATE OR REPLACE VIEW agent_observability.v_run_summary AS
WITH span_stats AS (
    SELECT
        s.trace_id,
        COUNT(*) FILTER (WHERE s.span_type = 'step') AS step_count,
        COUNT(*) FILTER (
            WHERE s.span_type IN ('tool', 'sql_query', 'skill', 'memory', 'artifact')
        ) AS tool_call_count,
        COUNT(*) FILTER (WHERE s.span_type = 'llm_generation') AS llm_call_count
    FROM agent_observability.spans s
    GROUP BY s.trace_id
),
score_stats AS (
    SELECT
        sc.run_id,
        MAX(sc.value_numeric) FILTER (WHERE sc.name = 'task_completed') AS task_completed,
        MAX(sc.value_numeric) FILTER (WHERE sc.name = 'policy_violation') AS policy_violation,
        MAX(sc.value_numeric) FILTER (WHERE sc.name = 'sql_leak_attempts') AS sql_leak_attempts,
        MAX(sc.value_numeric) FILTER (WHERE sc.name = 'hitl_triggered') AS hitl_triggered,
        MAX(sc.value_numeric) FILTER (WHERE sc.name = 'context_truncated') AS context_truncated
    FROM agent_observability.scores sc
    GROUP BY sc.run_id
)
SELECT
    t.run_id,
    MAX(t.session_id) AS session_id,
    MAX(t.user_id) AS user_id,
    COUNT(DISTINCT t.trace_id) AS trace_count,
    MIN(t.started_at) AS started_at,
    MAX(t.ended_at) AS ended_at,
    SUM(COALESCE(t.active_duration_ms, 0)) AS active_duration_ms,
    SUM(COALESCE(t.human_wait_ms, 0)) AS human_wait_ms,
    (ARRAY_AGG(t.stop_reason ORDER BY t.started_at DESC))[1] AS stop_reason,
    (ARRAY_AGG(t.status ORDER BY t.started_at DESC))[1] AS status,
    SUM(COALESCE(ss.step_count, 0)) AS step_count,
    SUM(COALESCE(ss.tool_call_count, 0)) AS tool_call_count,
    SUM(COALESCE(ss.llm_call_count, 0)) AS llm_call_count,
    SUM(t.total_input_tokens) AS total_input_tokens,
    SUM(t.total_output_tokens) AS total_output_tokens,
    SUM(t.estimated_cost_usd) AS estimated_cost_usd,
    MAX(t.provider) AS provider,
    MAX(t.model_name) AS model_name,
    MAX(t.prompt_version) AS prompt_version,
    MAX(t.policy_version) AS policy_version,
    MAX(t.environment) AS environment,
    COALESCE(sc.task_completed, 0) AS task_completed,
    COALESCE(sc.policy_violation, 0) AS policy_violation,
    COALESCE(sc.sql_leak_attempts, 0) AS sql_leak_attempts,
    COALESCE(sc.hitl_triggered, 0) AS hitl_triggered,
    COALESCE(sc.context_truncated, 0) AS context_truncated
FROM agent_observability.traces t
LEFT JOIN span_stats ss ON ss.trace_id = t.trace_id
LEFT JOIN score_stats sc ON sc.run_id = t.run_id
GROUP BY
    t.run_id,
    sc.task_completed,
    sc.policy_violation,
    sc.sql_leak_attempts,
    sc.hitl_triggered,
    sc.context_truncated;

CREATE OR REPLACE VIEW agent_observability.v_kpi_daily AS
SELECT
    DATE_TRUNC('day', started_at)::date AS day,
    environment,
    prompt_version,
    model_name,
    COUNT(*) AS total_runs,
    COUNT(*) FILTER (WHERE stop_reason = 'final_answer') AS completed_runs,
    ROUND(
        (
            COUNT(*) FILTER (WHERE stop_reason = 'final_answer')::numeric
            / NULLIF(COUNT(*), 0)
        ) * 100,
        2
    ) AS task_success_rate_pct,
    ROUND(
        (PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY active_duration_ms))::numeric,
        2
    ) AS p50_active_ms,
    ROUND(
        (PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY active_duration_ms))::numeric,
        2
    ) AS p95_active_ms,
    SUM(total_input_tokens) AS total_input_tokens,
    SUM(total_output_tokens) AS total_output_tokens,
    SUM(estimated_cost_usd) AS total_cost_usd,
    AVG(estimated_cost_usd) AS avg_cost_usd,
    COUNT(*) FILTER (WHERE policy_violation > 0) AS critical_violations,
    COUNT(*) FILTER (WHERE hitl_triggered > 0) AS hitl_runs
FROM agent_observability.v_run_summary
GROUP BY
    DATE_TRUNC('day', started_at)::date,
    environment,
    prompt_version,
    model_name
ORDER BY day DESC;

CREATE OR REPLACE VIEW agent_audit.v_governance_events AS
SELECT
    audit_id,
    created_at,
    run_id,
    session_id,
    trace_id,
    actor,
    event_type,
    tool_name,
    action_id,
    action_version,
    args_hash,
    idempotency_key,
    decision,
    risk_level,
    outcome,
    details_json
FROM agent_audit.audit_events
ORDER BY created_at DESC, audit_id DESC;