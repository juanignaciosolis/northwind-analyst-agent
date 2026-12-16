from __future__ import annotations

from typing import Any

from src.agent.tools.runtime import ExecutionContext, ToolResult
from src.agent.tools.schemas import LoadResourceSchema, LoadSkillSchema


def load_skill_instructions_tool(
    args: LoadSkillSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Carga el cuerpo de instrucciones de una Agent Skill desde los loaders del contexto (Nivel 2)."""
    params = LoadSkillSchema.model_validate(args)

    try:
        loaders = getattr(context, "skill_loaders", [])
        if not loaders:
            return ToolResult(
                ok=False,
                content="Error crítico: No hay skill_loaders configurados en el contexto de ejecución.",
                metadata={"error_type": "NoSkillLoadersError", "name": "load_skill_instructions_tool"},
            )

        skill_data = None
        for loader in loaders:
            try:
                skill_data = loader.load(params.skill_name)
                break
            except (ValueError, FileNotFoundError):
                continue

        if not skill_data:
            return ToolResult(
                ok=False,
                content=f"Skill '{params.skill_name}' no encontrada en ninguno de los loaders disponibles.",
                metadata={"error_type": "SkillNotFoundError", "name": "load_skill_instructions_tool"},
            )

        return ToolResult(
            ok=True,
            content=skill_data.get("instructions", ""),
            metadata={
                "name": "load_skill_instructions_tool",
                "skill": params.skill_name,
                "status": "success",
            },
        )

    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al cargar la skill '{params.skill_name}': {exc}",
            metadata={"error_type": type(exc).__name__, "name": "load_skill_instructions_tool"},
        )


def load_skill_reference_tool(
    args: LoadResourceSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Lee un archivo complementario de referencia dentro de una Agent Skill (Nivel 3)."""
    params = LoadResourceSchema.model_validate(args)

    try:
        loaders = getattr(context, "skill_loaders", [])
        if not loaders:
            return ToolResult(
                ok=False,
                content="Error crítico: No hay skill_loaders configurados en el contexto de ejecución.",
                metadata={"error_type": "NoSkillLoadersError", "name": "load_skill_reference_tool"},
            )

        content_text = None
        for loader in loaders:
            try:
                content_text = loader.load_resource(params.skill_name, params.relative_path)
                break
            except (ValueError, FileNotFoundError):
                continue

        if content_text is None:
            return ToolResult(
                ok=False,
                content=f"Recurso '{params.relative_path}' de la skill '{params.skill_name}' no encontrado en ningún loader.",
                metadata={"error_type": "ResourceNotFoundError", "name": "load_skill_reference_tool"},
            )

        return ToolResult(
            ok=True,
            content=content_text,
            metadata={
                "name": "load_skill_reference_tool",
                "skill": params.skill_name,
                "resource": params.relative_path,
                "status": "success",
            },
        )

    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al leer el recurso '{params.relative_path}' de la skill '{params.skill_name}': {exc}",
            metadata={"error_type": type(exc).__name__, "name": "load_skill_reference_tool"},
        )