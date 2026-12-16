from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field

from src.agent.tools import ExecutionContext, ToolPolicy, ToolRegistry

RunStatus = Literal[
    "new",
    "waiting_for_approval",
    "approved_pending_policy",
    "executing",
    "needs_recovery",
    "completed",
    "rejected",
    "failed",
]

DecisionKind = Literal["approve", "edit", "reject"]
RiskLevel = Literal["low", "medium", "high"]

PENDING_HITL_STATUSES: set[RunStatus] = {
    "waiting_for_approval",
    "approved_pending_policy",
}


def utc_now_iso() -> str:
    """Devuelve el instante actual en UTC en formato ISO-8601."""
    return datetime.now(timezone.utc).isoformat()


def canonical_hash(value: Any) -> str:
    """Calcula una huella SHA-256 determinística para un valor JSON-serializable."""
    raw = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ProposedAction(BaseModel):
    """Propuesta versionada de acción sensible pendiente de revisión humana (C11)."""

    action_id: str = Field(default_factory=lambda: "act-" + str(uuid.uuid4()))
    tool_name: str
    args: dict[str, Any]
    rationale: str
    evidence_used: list[str] = Field(default_factory=list)
    risk_level: RiskLevel = "medium"
    version: int = Field(default=1, ge=1)
    args_hash: str
    idempotency_key: str


# Alias alineado al vocabulario de Clase 11
PendingAction = ProposedAction


class HumanDecision(BaseModel):
    """Decisión humana estructurada ligada a una propuesta, versión y hash exactos (C11)."""

    decision: DecisionKind
    actor: str = Field(min_length=2)
    action_id: str
    proposal_version: int = Field(ge=1)
    args_hash: str
    edited_args: dict[str, Any] | None = None
    comment: str = ""


class AgentRunState(BaseModel):
    """Estado operativo durable y versionado de una ejecución HITL (C11)."""

    run_id: str = Field(default_factory=lambda: "run-" + str(uuid.uuid4()))
    thread_id: str
    user_message: str
    context_capsule: dict[str, Any] = Field(default_factory=dict)
    status: RunStatus = "new"
    pending_action: ProposedAction | None = None
    last_decision: HumanDecision | None = None
    result: dict[str, Any] | None = None
    checkpoint_version: int = 0
    events: list[dict[str, Any]] = Field(default_factory=list)


class StaleCheckpointError(RuntimeError):
    """El State parte de una versión anterior a la última persistida (optimistic concurrency)."""


class DecisionMismatchError(ValueError):
    """La decisión humana no coincide con el `action_id`, versión o `args_hash` vigente."""


class InvalidTransitionError(ValueError):
    """El workflow intentó una transición no permitida desde su `status` actual."""


class JsonCheckpointStore:
    """Almacén local de snapshots JSON versionados por `run_id` (C11)."""

    def __init__(self, path: str | Path) -> None:
        """Inicializa el archivo JSON de checkpoints si no existe."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text("{}", encoding="utf-8")

    def save(self, state: AgentRunState) -> AgentRunState:
        """Persiste un snapshot del State verificando versión para evitar sobrescrituras obsoletas."""
        raw = self.path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
        current = data.get(state.run_id)
        current_version = current["version"] if current else 0

        if state.checkpoint_version != current_version:
            raise StaleCheckpointError(
                f"snapshot viejo: state={state.checkpoint_version}, "
                f"store={current_version}"
            )

        new_version = current_version + 1
        saved = state.model_copy(update={"checkpoint_version": new_version})
        data[state.run_id] = {
            "version": new_version,
            "state": saved.model_dump(),
        }
        self.path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return saved

    def load(self, run_id: str) -> AgentRunState:
        """Recupera y valida el último snapshot persistido de un `run_id`."""
        raw = self.path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
        if run_id not in data:
            raise KeyError(f"Run inexistente: {run_id}")
        return AgentRunState.model_validate(data[run_id]["state"])

    def find_pending_by_thread(self, thread_id: str) -> AgentRunState | None:
        """Busca un run pendiente de decisión humana para el `thread_id` indicado."""
        raw = self.path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
        for entry in data.values():
            raw_state = entry.get("state", {})
            if (
                raw_state.get("thread_id") == thread_id
                and raw_state.get("status") in PENDING_HITL_STATUSES
            ):
                return AgentRunState.model_validate(raw_state)
        return None


def add_event(state: AgentRunState, event: str, **metadata: Any) -> None:
    """Agrega un hecho auditable al event log del State."""
    state.events.append(
        {
            "event_id": "evt-" + str(uuid.uuid4()),
            "event": event,
            "timestamp": utc_now_iso(),
            **metadata,
        }
    )


def build_action(
    *,
    tool_name: str,
    args: dict[str, Any],
    rationale: str,
    evidence_used: list[str],
    risk_level: RiskLevel,
    action_id: str | None = None,
    version: int = 1,
) -> ProposedAction:
    """Construye una propuesta versionada con `args_hash` e `idempotency_key` estables."""
    resolved_action_id = action_id or "act-" + str(uuid.uuid4())
    args_digest = canonical_hash(args)
    return ProposedAction(
        action_id=resolved_action_id,
        tool_name=tool_name,
        args=dict(args),
        rationale=rationale,
        evidence_used=list(evidence_used),
        risk_level=risk_level,
        version=version,
        args_hash=args_digest,
        idempotency_key=f"{tool_name}:{resolved_action_id}:v{version}:{args_digest}",
    )


def prepare_action(
    state: AgentRunState,
    *,
    tool_name: str,
    args: dict[str, Any],
    rationale: str,
    evidence_used: list[str],
    risk_level: RiskLevel = "medium",
) -> AgentRunState:
    """Prepara una acción sensible y mueve el run al estado `waiting_for_approval`."""
    if state.status != "new":
        raise InvalidTransitionError(f"prepare no permitido desde {state.status}")

    state.pending_action = build_action(
        tool_name=tool_name,
        args=args,
        rationale=rationale,
        evidence_used=evidence_used,
        risk_level=risk_level,
    )
    state.status = "waiting_for_approval"
    add_event(
        state,
        "approval_requested",
        action_id=state.pending_action.action_id,
        proposal_version=state.pending_action.version,
        args_hash=state.pending_action.args_hash,
        risk_level=state.pending_action.risk_level,
    )
    return state


def _assert_decision_targets_current_proposal(
    action: ProposedAction,
    decision: HumanDecision,
) -> None:
    """Comprueba que la decisión corresponda exactamente a la propuesta vigente."""
    if decision.action_id != action.action_id:
        raise DecisionMismatchError("action_id no coincide con la propuesta actual")
    if decision.proposal_version != action.version:
        raise DecisionMismatchError("proposal_version obsoleta")
    if decision.args_hash != action.args_hash:
        raise DecisionMismatchError("args_hash no coincide con la propuesta actual")


def apply_human_decision(
    state: AgentRunState,
    decision_payload: dict[str, Any],
    *,
    editable_fields: set[str] | None = None,
) -> AgentRunState:
    """Aplica `approve`, `edit` (nueva versión) o `reject` sobre la propuesta vigente."""
    if state.status != "waiting_for_approval":
        raise InvalidTransitionError(f"el run no espera aprobación: {state.status}")
    if state.pending_action is None:
        raise InvalidTransitionError("no existe pending_action")

    action = state.pending_action
    decision = HumanDecision.model_validate(decision_payload)
    _assert_decision_targets_current_proposal(action, decision)

    if decision.decision == "edit":
        if not decision.edited_args:
            raise ValueError("edit requiere edited_args")
        allowed = set(action.args) if editable_fields is None else set(editable_fields)
        forbidden = set(decision.edited_args) - allowed
        if forbidden:
            raise ValueError("campos no editables: " + ", ".join(sorted(forbidden)))

    state.last_decision = decision
    add_event(
        state,
        "human_decision",
        decision=decision.decision,
        actor=decision.actor,
        action_id=action.action_id,
        proposal_version=action.version,
        args_hash=action.args_hash,
        comment=decision.comment,
    )

    if decision.decision == "reject":
        state.status = "rejected"
        return state

    if decision.decision == "edit":
        new_args = {**action.args, **decision.edited_args}
        new_action = build_action(
            tool_name=action.tool_name,
            args=new_args,
            rationale=action.rationale,
            evidence_used=action.evidence_used,
            risk_level=action.risk_level,
            action_id=action.action_id,
            version=action.version + 1,
        )
        state.pending_action = new_action
        state.status = "waiting_for_approval"
        add_event(
            state,
            "proposal_edited",
            action_id=new_action.action_id,
            old_version=action.version,
            new_version=new_action.version,
            args_hash=new_action.args_hash,
        )
        return state

    state.status = "approved_pending_policy"
    return state


def mark_policy_authorized(
    state: AgentRunState,
    *,
    validated_args: dict[str, Any],
) -> AgentRunState:
    """Registra que Validation + Policy habilitaron la propuesta aprobada."""
    if state.status != "approved_pending_policy":
        raise InvalidTransitionError(f"Policy no esperada desde {state.status}")
    state.status = "executing"
    add_event(
        state,
        "policy_authorized",
        action_id=state.pending_action.action_id if state.pending_action else None,
        validated_args_hash=canonical_hash(validated_args),
    )
    return state


def mark_policy_denied(
    state: AgentRunState,
    *,
    reason: str,
) -> AgentRunState:
    """Finaliza el run en `failed` cuando Policy rechaza una propuesta ya aprobada."""
    if state.status != "approved_pending_policy":
        raise InvalidTransitionError(f"Policy no esperada desde {state.status}")
    state.status = "failed"
    add_event(state, "policy_denied", reason=reason)
    return state


def build_policy_context(
    *,
    run_id: str,
    actor: str,
    base_context: ExecutionContext,
) -> ExecutionContext:
    """Construye el contexto confiable para Policy sin derivar permisos del campo `actor`."""
    _ = actor  # Conservado en firma por trazabilidad; jamás amplía privilegios
    return ExecutionContext(
        user_id=base_context.user_id,
        session_id=base_context.session_id,
        role=base_context.role,
        workspace_ids=list(base_context.workspace_ids),
        project_id=base_context.project_id,
        course_id=base_context.course_id,
        allow_drafts=base_context.allow_drafts,
        allow_external_writes=base_context.allow_external_writes,
        run_id=run_id,
        db_pool=base_context.db_pool,
        db_user=base_context.db_user,
        db_has_write_permissions=base_context.db_has_write_permissions,
        write_db_pool=base_context.write_db_pool,
        memory_store=base_context.memory_store,
        skill_loaders=list(base_context.skill_loaders),
        tracer=base_context.tracer,
        audit_store=base_context.audit_store,
    )


def reauthorize_current_action(
    state: AgentRunState,
    *,
    policy_registry: ToolRegistry,
    policy: ToolPolicy,
    base_context: ExecutionContext,
) -> tuple[AgentRunState, dict[str, Any] | None, str | None]:
    """Revalida schema, `args_hash` y ToolPolicy después de la aprobación humana (C11)."""
    if state.status != "approved_pending_policy":
        raise InvalidTransitionError(f"reauthorize no permitido desde {state.status}")
    if state.pending_action is None:
        raise InvalidTransitionError("no existe pending_action")
    if state.last_decision is None or state.last_decision.decision != "approve":
        raise InvalidTransitionError("falta una aprobación vigente")

    tool = policy_registry.tools.get(state.pending_action.tool_name)
    if tool is None:
        error = "Tool no registrada."
        state.status = "failed"
        add_event(state, "tool_missing", tool_name=state.pending_action.tool_name)
        return state, None, error

    try:
        validated_args = (
            tool.args_model.model_validate(state.pending_action.args).model_dump()
            if tool.args_model
            else dict(state.pending_action.args)
        )
    except Exception as exc:
        error = f"Validation error: {exc}"
        state.status = "failed"
        add_event(state, "validation_failed", error=error)
        return state, None, error

    policy_context = build_policy_context(
        run_id=state.run_id,
        actor=state.last_decision.actor,
        base_context=base_context,
    )
    denial = policy.authorize(policy_context, tool, validated_args)
    if denial:
        state = mark_policy_denied(state, reason=denial)
        return state, None, denial

    if canonical_hash(validated_args) != state.pending_action.args_hash:
        error = "Los argumentos validados difieren de la propuesta aprobada."
        state = mark_policy_denied(state, reason=error)
        return state, None, error

    state = mark_policy_authorized(state, validated_args=validated_args)
    return state, validated_args, None