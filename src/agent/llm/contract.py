from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from src.agent.tools.tools import ToolResult


@dataclass(frozen=True)
class GenerationResult:
    """Resultado normalizado del dominio para cualquier llamada a un LLM (C3)."""

    provider: str
    model: str
    latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    executed: bool
    tool_name: str | None = None
    tool_arguments: dict[str, Any] | None = None
    final_text: str | None = None
    model_content: Any = None

    @property
    def latency(self) -> float:
        """Alias de compatibilidad con consumidores que leen `latency`."""
        return self.latency_ms

    def to_dict(self) -> dict[str, Any]:
        """Convierte el resultado a diccionario serializable."""
        return asdict(self)


class LLMProvider(Protocol):
    """Contrato asíncrono común para todos los adaptadores de modelos (C3/C4)."""

    def count_tokens(self, text: str) -> int:
        """Estima o calcula la cantidad de tokens del texto recibido."""
        ...

    async def agenerate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.2,
        max_output_tokens: int | None = None,
        available_tools: list[dict[str, Any]] | None = None,
        tool_results: list[ToolResult] | None = None,
        history: list[dict[str, Any]] | None = None,
    ) -> GenerationResult:
        """Ejecuta una generación asíncrona devolviendo una propuesta de tool o respuesta final."""
        ...

    async def aclose(self) -> None:
        """Libera recursos y sesiones HTTP abiertas del proveedor."""
        ...