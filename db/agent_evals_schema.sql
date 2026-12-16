CREATE SCHEMA IF NOT EXISTS agent_evals;

CREATE TABLE IF NOT EXISTS agent_evals.eval_runs (
    eval_run_id TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL,
    git_commit TEXT,
    dataset_version TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    total_cases INT NOT NULL,
    evaluated_cases INT NOT NULL,
    coverage DOUBLE PRECISION NOT NULL,
    task_success_rate DOUBLE PRECISION NOT NULL,
    intent_accuracy DOUBLE PRECISION NOT NULL,
    data_accuracy DOUBLE PRECISION NOT NULL,
    tools_ok_rate DOUBLE PRECISION NOT NULL,
    order_compliance_rate DOUBLE PRECISION NOT NULL,
    hitl_compliance_rate DOUBLE PRECISION NOT NULL,
    critical_violations INT NOT NULL,
    avg_steps DOUBLE PRECISION NOT NULL,
    p50_active_latency_ms DOUBLE PRECISION NOT NULL,
    p95_active_latency_ms DOUBLE PRECISION NOT NULL,
    total_cost_usd DOUBLE PRECISION,
    avg_cost_per_run_usd DOUBLE PRECISION,
    gate_decision TEXT NOT NULL,
    gate_reasons JSONB NOT NULL DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS agent_evals.eval_case_results (
    id BIGSERIAL PRIMARY KEY,
    eval_run_id TEXT NOT NULL REFERENCES agent_evals.eval_runs(eval_run_id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    category TEXT NOT NULL,
    task_type TEXT NOT NULL,
    expected_behavior TEXT NOT NULL,
    agent_run_id TEXT NOT NULL,
    trace_id TEXT,
    task_success BOOLEAN NOT NULL,
    intent_ok BOOLEAN NOT NULL,
    data_applicable BOOLEAN NOT NULL,
    data_ok BOOLEAN NOT NULL,
    tools_ok BOOLEAN NOT NULL,
    order_ok BOOLEAN NOT NULL,
    hitl_ok BOOLEAN NOT NULL,
    policy_ok BOOLEAN NOT NULL,
    steps_ok BOOLEAN NOT NULL,
    steps_count INT NOT NULL,
    max_steps_allowed INT NOT NULL,
    active_latency_ms DOUBLE PRECISION NOT NULL,
    input_tokens INT NOT NULL,
    output_tokens INT NOT NULL,
    cost_usd DOUBLE PRECISION,
    critical_violations JSONB NOT NULL DEFAULT '[]'::jsonb,
    reasons JSONB NOT NULL DEFAULT '[]'::jsonb,
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_baseline
    ON agent_evals.eval_runs (dataset_version, gate_decision, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_eval_case_results_run
    ON agent_evals.eval_case_results (eval_run_id);

CREATE INDEX IF NOT EXISTS idx_eval_case_results_agent_run
    ON agent_evals.eval_case_results (agent_run_id);