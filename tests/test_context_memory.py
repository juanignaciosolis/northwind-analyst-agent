from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import pytest

from src.agent.context import build_agent_context
from src.agent.memory import InMemoryDataStore, MemoryCandidate, evaluate_write
from src.agent.skills import SKILL_DIR, SkillLoader


def _word_tokens(text: str | None) -> int:
    if not text:
        return 0
    return max(1, len(str(text).split()))


def test_context_builder_deduplicates_and_degrades_history_first() -> None:
    obs = [
        SimpleNamespace(content="resultado duplicado", metadata={"name": "execute_query_tool"}),
        SimpleNamespace(content="resultado duplicado", metadata={"name": "execute_query_tool"}),
    ]
    history = [
        {"role": "user", "content": "Turno viejo uno " + ("x" * 120)},
        {"role": "assistant", "content": "Respuesta vieja uno " + ("y" * 120)},
        {"role": "user", "content": "Turno reciente"},
    ]

    full_ctx = build_agent_context(
        system_prompt="Reglas",
        user_message="Pregunta",
        available_tools=[],
        observations=obs,
        conversation=None,
        token_counter=_word_tokens,
        total_budget_tokens=5000,
        reserve_output_tokens=0,
    )
    assert full_ctx.budget_report["observations_deduplicated"] == 1
    assert len(full_ctx.observations) == 1

    class _FakeConv:
        def as_dicts(self, keep_last: int):
            return list(history[-keep_last:])

    tight_budget = _word_tokens("Reglas Pregunta") + _word_tokens(history[-1]["content"]) + 3
    trimmed_ctx = build_agent_context(
        system_prompt="Reglas",
        user_message="Pregunta",
        available_tools=[],
        observations=[],
        conversation=_FakeConv(),
        token_counter=_word_tokens,
        total_budget_tokens=tight_budget,
        reserve_output_tokens=0,
    )
    assert trimmed_ctx.budget_report["history_dropped_messages"] >= 1
    assert trimmed_ctx.budget_report["used_input_tokens"] <= tight_budget


def test_skill_loader_progressive_disclosure_and_path_traversal_guard(tmp_path: Path) -> None:
    skill_dir = tmp_path / "sample-skill"
    refs_dir = skill_dir / "references"
    refs_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: sample-skill\ndescription: Skill de prueba\n---\n# Cuerpo\nPaso 1.",
        encoding="utf-8",
    )
    (refs_dir / "guide.md").write_text("Guía interna", encoding="utf-8")

    loader = SkillLoader(tmp_path)
    summaries = loader.list_summaries()
    assert len(summaries) == 1
    assert summaries[0]["name"] == "sample-skill"
    assert not any(ev["event"] == "skill_body_load" for ev in loader.events)

    loaded = loader.load("sample-skill")
    assert "Paso 1." in loaded["instructions"]
    assert loader.load_resource("sample-skill", "references/guide.md") == "Guía interna"

    with pytest.raises(ValueError, match="fuera de la Skill"):
        loader.load_resource("sample-skill", "../secrets.txt")

    assert SKILL_DIR.exists()


def test_memory_write_gate_enforces_durability_and_confirmation() -> None:
    ok = evaluate_write(
        MemoryCandidate(
            kind="kpi_definition",
            key="net_sales",
            value="SUM(salesamount)",
            confirmed=True,
            durable=True,
        )
    )
    assert ok.allowed

    unconfirmed = evaluate_write(
        MemoryCandidate(
            kind="kpi_definition",
            key="net_sales",
            value="SUM(salesamount)",
            confirmed=False,
            durable=True,
        )
    )
    assert not unconfirmed.allowed

    ephemeral = evaluate_write(
        MemoryCandidate(
            kind="user_preference",
            key="temp_session_note",
            value="solo hoy",
            confirmed=True,
            durable=False,
        )
    )
    assert not ephemeral.allowed

    mem_store = InMemoryDataStore()
    assert mem_store.list_ids("missing") == []