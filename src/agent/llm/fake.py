from __future__ import annotations

import asyncio
from collections import deque
import time
from typing import Any, Iterable, TYPE_CHECKING

from src.agent.llm.contract import GenerationResult
from src.utils.validators import validate_temperature, validate_user_message

if TYPE_CHECKING:
    from src.agent.tools.tools import ToolResult


class FakeProvider:
    """Mock determinístico de LLMProvider para pruebas unitarias sin red ni costo (C3/C15)."""

    def __init__(
        self,
        model: str = "fake-llm",
        *,
        scripted_responses: Iterable[GenerationResult | Exception] | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.model = model
        self.delay_seconds = delay_seconds
        self._queue: deque[GenerationResult | Exception] = deque(scripted_responses or [])
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def enqueue(self, item: GenerationResult | Exception) -> None:
        """Agrega una respuesta o excepción a la cola de respuestas guionadas."""
        self._queue.append(item)

    def count_tokens(self, text: str) -> int:
        """Estimación determinística de tokens por palabras para tests de presupuesto."""
        clean = str(text).strip()
        return max(1, len(clean.split())) if clean else 0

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
        """Devuelve la próxima respuesta guionada o una respuesta sintética determinística."""
        clean_prompt = validate_user_message(prompt)
        validate_temperature(temperature)

        self.calls.append(
            {
                "prompt": clean_prompt,
                "system": system,
                "temperature": temperature,
                "max_output_tokens": max_output_tokens,
                "available_tools": available_tools,
                "tool_results": list(tool_results or []),
                "history": list(history or []),
            }
        )

        started = time.perf_counter()
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)

        if self._queue:
            next_item = self._queue.popleft()
            if isinstance(next_item, Exception):
                raise next_item
            return next_item

        answer = f"Respuesta simulada para: {clean_prompt[:120]}"
        in_tokens = self.count_tokens(clean_prompt)
        out_tokens = self.count_tokens(answer)
        return GenerationResult(
            provider="fake",
            model=self.model,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            total_tokens=in_tokens + out_tokens,
            executed=False,
            tool_name=None,
            tool_arguments=None,
            final_text=answer,
        )

    async def aclose(self) -> None:
        """Marca el proveedor fake como cerrado."""
        self.closed = True


# Alias descriptivo
FakeLLMProvider = FakeProvider