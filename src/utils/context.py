from dataclasses import dataclass
from typing import Any, Callable
import json
from types import SimpleNamespace

from src.settings import settings
from src.agent.llm import build_provider
from src.agent.llm.contract import LLMProvider
from src.agent.artifacts.conversation_history import Conversation
from src.agent.tools.tools import ToolResult


TOOL_PRIORITY: dict[str, int] = {
    "recall_memory_tool": 95,
    "save_memory_tool": 90,
    "supersede_memory_tool": 90,
    "load_skill_instructions_tool": 88,
    "load_skill_reference_tool": 85,
    "execute_query_tool": 80,
    "summarize_dataframe_tool": 80,
    "create_plotly_chart_tool": 75,
}


def _to_text(content: Any) -> str:
    """Convierte cualquier contenido a texto determinista."""
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)


def _norm_key(content: Any) -> str:
    """Normaliza espacios para comparar contenido sin importar indentación."""
    return " ".join(_to_text(content).split())


def _deduplicate_observations(
    observations: list[ToolResult],
) -> tuple[list[ToolResult], int]:
    """Elimina observaciones duplicadas conservando la última aparición."""
    seen: set[str] = set()
    deduped_rev: list[ToolResult] = []
    removed = 0

    for obs in reversed(observations):
        key = _norm_key(obs.content)
        if key in seen:
            removed += 1
            continue
        seen.add(key)
        deduped_rev.append(obs)

    deduped_rev.reverse()
    return deduped_rev, removed


def _deduplicate_history(
    history: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Elimina turnos duplicados en la conversación borrando el par (user, assistant)."""
    chunks: list[list[dict[str, Any]]] = []
    i = 0
    while i < len(history):
        if (
            i + 1 < len(history)
            and history[i].get("role") == "user"
            and history[i + 1].get("role") == "assistant"
        ):
            chunks.append([history[i], history[i + 1]])
            i += 2
        else:
            chunks.append([history[i]])
            i += 1

    seen: set[tuple[str, ...]] = set()
    deduped_chunks_rev: list[list[dict[str, Any]]] = []
    removed_messages = 0

    for chunk in reversed(chunks):
        if len(chunk) == 2:
            key = (
                "pair",
                _norm_key(chunk[0].get("content", "")),
                _norm_key(chunk[1].get("content", "")),
            )
        else:
            key = (
                "single",
                str(chunk[0].get("role", "")),
                _norm_key(chunk[0].get("content", "")),
            )

        if key in seen:
            removed_messages += len(chunk)
            continue

        seen.add(key)
        deduped_chunks_rev.append(chunk)

    deduped_chunks_rev.reverse()
    deduped_history = [msg for chunk in deduped_chunks_rev for msg in chunk]
    return deduped_history, removed_messages


def _truncate_text_to_tokens(
    text: str,
    max_tokens: int,
    token_counter: Callable[[str], int],
) -> tuple[str, int]:
    """Recorta `text` para que entre en `max_tokens`. Devuelve `(texto, tokens)`."""
    if not text or max_tokens <= 0:
        return "", 0

    low, high = 0, len(text)
    best_text = ""
    best_tokens = 0

    while low <= high:
        mid = (low + high) // 2
        candidate = text[:mid].rstrip() + "…"
        cand_tokens = token_counter(candidate)
        if cand_tokens <= max_tokens:
            best_text = candidate
            best_tokens = cand_tokens
            low = mid + 1
        else:
            high = mid - 1

    return best_text, best_tokens


def prepare_agent_input(
    *,
    system_prompt: str | None,
    user_message: str,
    available_tools: list[dict[str, Any]] | None,
    observations: list[ToolResult] | None,
    conversation: Conversation | None,
    token_counter: Callable[[str], int],
    total_budget_tokens: int = 16000,
    reserve_output_tokens: int = 1500,
    keep_last_messages: int = 10,
) -> dict[str, Any]:
    """Presupuesta los inputs antes de `decide_next` deduplicando y degradando solo si hay overflow."""
    input_budget = total_budget_tokens - reserve_output_tokens
    if input_budget <= 0:
        raise ValueError("total_budget_tokens debe superar reserve_output_tokens")

    # 1. Bloques obligatorios (no se degradan)
    sys_tokens = token_counter(system_prompt) if system_prompt else 0
    user_tokens = token_counter(user_message)
    tools_tokens = (
        token_counter(json.dumps(available_tools, ensure_ascii=False))
        if available_tools
        else 0
    )
    fixed_tokens = sys_tokens + user_tokens + tools_tokens

    if fixed_tokens > input_budget:
        raise RuntimeError(
            f"Presupuesto insuficiente para bloques obligatorios "
            f"({fixed_tokens} > {input_budget} tokens)."
        )

    # 2. Deduplicación y medición inicial de bloques degradables
    obs_list, deduped_obs = (
        _deduplicate_observations(observations) if observations else ([], 0)
    )
    obs_contents = [_to_text(obs.content) for obs in obs_list]
    obs_tokens = [token_counter(c) for c in obs_contents]

    raw_history = (
        conversation.as_dicts(keep_last_messages) if conversation is not None else None
    )
    history, deduped_hist_msgs = (
        _deduplicate_history(raw_history) if raw_history is not None else (None, 0)
    )
    hist_tokens = (
        [token_counter(json.dumps(m, ensure_ascii=False)) for m in history]
        if history
        else []
    )

    total_obs_tokens = sum(obs_tokens)
    total_hist_tokens = sum(hist_tokens)
    overflow = (fixed_tokens + total_obs_tokens + total_hist_tokens) - input_budget

    dropped_messages = 0
    truncated_obs_log: list[dict[str, Any]] = []

    # 3. Degradación solo si hay overflow
    if overflow > 0:
        # 3a. Descartar mensajes más viejos de `history`
        if history:
            start_idx = 0
            while start_idx < len(history) and overflow > 0:
                overflow -= hist_tokens[start_idx]
                total_hist_tokens -= hist_tokens[start_idx]
                start_idx += 1
            if start_idx > 0:
                dropped_messages = start_idx
                history = history[start_idx:]

        # 3b. Truncar `observations` in-place de menor a mayor prioridad
        if overflow > 0 and obs_list:
            last_idx = len(obs_list) - 1
            degradation_order = sorted(
                range(len(obs_list)),
                key=lambda i: (
                    TOOL_PRIORITY.get(
                        (obs_list[i].metadata or {}).get("name", ""), 70
                    )
                    + (10 if i == last_idx else 0),
                    i,
                ),
            )

            for idx in degradation_order:
                if overflow <= 0:
                    break
                current = obs_tokens[idx]
                if current == 0:
                    continue

                target = max(0, current - overflow)
                trimmed, new_tokens = _truncate_text_to_tokens(
                    obs_contents[idx],
                    target,
                    token_counter,
                )
                saved = current - new_tokens
                if saved > 0:
                    obs_list[idx].content = trimmed
                    obs_tokens[idx] = new_tokens
                    total_obs_tokens -= saved
                    overflow -= saved
                    truncated_obs_log.append({
                        "index": idx,
                        "tool": (obs_list[idx].metadata or {}).get("name"),
                        "before_tokens": current,
                        "after_tokens": new_tokens,
                    })

    used_total = fixed_tokens + total_obs_tokens + total_hist_tokens

    return {
        "system_prompt": system_prompt,
        "user_message": user_message,
        "available_tools": available_tools,
        "observations": obs_list,
        "history": history,
        "budget_report": {
            "input_budget_tokens": input_budget,
            "reserved_output_tokens": reserve_output_tokens,
            "fixed_tokens": fixed_tokens,
            "observations_tokens": total_obs_tokens,
            "history_tokens": total_hist_tokens,
            "used_input_tokens": used_total,
            "remaining_input_tokens": input_budget - used_total,
            "observations_deduplicated": deduped_obs,
            "history_deduplicated_messages": deduped_hist_msgs,
            "observations_truncated": truncated_obs_log,
            "history_dropped_messages": dropped_messages,
        },
    }


if __name__ == "__main__":

    client = build_provider(settings)

    class FakeConversation:
        def __init__(self, messages: list[dict[str, str]]):
            self._messages = messages

        def as_dicts(self, keep_last: int) -> list[dict[str, str]]:
            return list(self._messages[-keep_last:])

    def make_obs(tool_name: str, content: Any) -> SimpleNamespace:
        return SimpleNamespace(content=content, metadata={"name": tool_name})

    def print_prepared(title: str, prepared: dict[str, Any]) -> None:
        print(f"\n=== {title} ===")
        print("Budget:", json.dumps(prepared["budget_report"], ensure_ascii=False, indent=2))
        print("History:", prepared["history"])
        print("Observations:")
        for i, obs in enumerate(prepared["observations"]):
            name = (obs.metadata or {}).get("name")
            content = str(obs.content)
            preview = (
                content
                if len(content) <= 80
                else f"{content[:40]} ... {content[-20:]} (len={len(content)})"
            )
            print(f"  [{i}] {name}: {preview!r}")

    # 1. Sin overflow: todo intacto
    conv_ok = FakeConversation([
        {"role": "user", "content": "hola"},
        {"role": "assistant", "content": "buenas"},
    ])
    res_ok = prepare_agent_input(
        system_prompt="Reglas",
        user_message="Ventas del último mes",
        available_tools=[{"name": "execute_query_tool"}],
        observations=[make_obs("execute_query_tool", "resultado corto")],
        conversation=conv_ok,
        token_counter=client.count_tokens,
        total_budget_tokens=2000,
        reserve_output_tokens=200,
    )
    assert res_ok["budget_report"]["history_dropped_messages"] == 0
    assert res_ok["budget_report"]["observations_truncated"] == []
    print_prepared("1. Sin overflow", res_ok)

    # 2. Overflow leve: descarta history viejo antes de tocar observations
    conv_long = FakeConversation([
        {"role": "user", "content": "M1 " + ("x" * 120)},
        {"role": "assistant", "content": "M2 " + ("y" * 120)},
        {"role": "user", "content": "M3 corto"},
    ])
    obs_keep = [make_obs("execute_query_tool", "dato importante")]
    baseline_2 = prepare_agent_input(
        system_prompt="Sys",
        user_message="Pregunta",
        available_tools=[],
        observations=[make_obs("execute_query_tool", "dato importante")],
        conversation=conv_long,
        token_counter=client.count_tokens,
        total_budget_tokens=5000,
        reserve_output_tokens=0,
    )["budget_report"]

    tight_budget_2 = baseline_2["used_input_tokens"] - 40
    res_hist = prepare_agent_input(
        system_prompt="Sys",
        user_message="Pregunta",
        available_tools=[],
        observations=obs_keep,
        conversation=conv_long,
        token_counter=client.count_tokens,
        total_budget_tokens=tight_budget_2,
        reserve_output_tokens=0,
    )
    assert res_hist["budget_report"]["history_dropped_messages"] >= 1
    assert res_hist["budget_report"]["observations_truncated"] == []
    assert obs_keep[0].content == "dato importante"
    assert res_hist["budget_report"]["used_input_tokens"] <= tight_budget_2
    print_prepared("2. Overflow en history", res_hist)

    # 3. Overflow fuerte: trunca observations in-place por prioridad
    obs_low = make_obs("create_plotly_chart_tool", "G" * 400)   # prio 75
    obs_high = make_obs("recall_memory_tool", "M" * 400)        # prio 95
    obs_latest = make_obs("execute_query_tool", "Q" * 400)      # prio 80 + 10

    obs_low_tokens = client.count_tokens(obs_low.content)
    baseline_3 = prepare_agent_input(
        system_prompt="Sys",
        user_message="Pregunta",
        available_tools=[],
        observations=[
            make_obs("create_plotly_chart_tool", "G" * 400),
            make_obs("recall_memory_tool", "M" * 400),
            make_obs("execute_query_tool", "Q" * 400),
        ],
        conversation=None,
        token_counter=client.count_tokens,
        total_budget_tokens=5000,
        reserve_output_tokens=0,
    )["budget_report"]

    tight_budget_3 = baseline_3["used_input_tokens"] - max(1, obs_low_tokens // 2)
    res_obs = prepare_agent_input(
        system_prompt="Sys",
        user_message="Pregunta",
        available_tools=[],
        observations=[obs_low, obs_high, obs_latest],
        conversation=None,
        token_counter=client.count_tokens,
        total_budget_tokens=tight_budget_3,
        reserve_output_tokens=0,
    )
    assert res_obs["budget_report"]["used_input_tokens"] <= tight_budget_3
    assert res_obs["budget_report"]["observations_truncated"][0]["tool"] == "create_plotly_chart_tool"
    assert obs_high.content == "M" * 400
    assert obs_latest.content == "Q" * 400
    assert obs_low.content.endswith("…") or obs_low.content == ""
    print_prepared("3. Overflow en observations", res_obs)

    # 4. Bloques obligatorios exceden presupuesto: debe fallar
    fixed_sys = "A" * 400
    fixed_user = "B" * 400
    fixed_cost = client.count_tokens(fixed_sys) + client.count_tokens(fixed_user)
    try:
        prepare_agent_input(
            system_prompt=fixed_sys,
            user_message=fixed_user,
            available_tools=[],
            observations=[],
            conversation=None,
            token_counter=client.count_tokens,
            total_budget_tokens=max(2, fixed_cost),
            reserve_output_tokens=1,
        )
        raise AssertionError("Debía lanzar RuntimeError")
    except RuntimeError as exc:
        print(f"\n=== 4. Error esperado ===\n{exc}")

    # 5. Deduplicación simple en observations y pares (user, assistant) en history
    conv_dups = FakeConversation([
        {"role": "user", "content": "Cargar skill sql"},
        {"role": "assistant", "content": "Reglas SQL cargadas"},
        {"role": "user", "content": "Ventas por categoría"},
        {"role": "assistant", "content": "Bebidas lidera con 25%"},
        {"role": "user", "content": "Cargar skill sql"},
        {"role": "assistant", "content": "Reglas SQL cargadas"},
    ])
    obs_dups = [
        make_obs("load_skill_instructions_tool", "Reglas SQL cargadas"),
        make_obs("execute_query_tool", {"mes": "enero", "total": 100}),
        make_obs("load_skill_instructions_tool", "Reglas   SQL\ncargadas"),
        make_obs("execute_query_tool", {"total": 100, "mes": "enero"}),
    ]
    res_dedup = prepare_agent_input(
        system_prompt="Sys",
        user_message="Continuar",
        available_tools=[],
        observations=obs_dups,
        conversation=conv_dups,
        token_counter=client.count_tokens,
        total_budget_tokens=5000,
        reserve_output_tokens=0,
    )
    assert res_dedup["budget_report"]["observations_deduplicated"] == 2
    assert res_dedup["budget_report"]["history_deduplicated_messages"] == 2
    assert len(res_dedup["observations"]) == 2
    assert len(res_dedup["history"]) == 4
    print_prepared("5. Deduplicación simple", res_dedup)

    print("\nTodas las pruebas de context.py pasaron.")