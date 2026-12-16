from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, TYPE_CHECKING

from openai import AsyncOpenAI
import tiktoken

from src.agent.llm.contract import GenerationResult
from src.prompts.user_prompt import wrap_user_message
from src.settings import settings
from src.utils.decorators import aretry_backoff
from src.utils.errors import (
    InvalidRequestError,
    ProviderConfigurationError,
    ProviderTimeoutError,
    RateLimitError,
    TransientProviderError,
)
from src.utils.validators import validate_temperature

if TYPE_CHECKING:
    from src.agent.tools.tools import ToolResult

logger = logging.getLogger(__name__)


class OpenAIProvider:
    """Adaptador asíncrono para OpenAI Responses API con Function Calling y concurrencia acotada (C3/C9)."""

    def __init__(
        self,
        api_key: str | None,
        model: str,
        *,
        max_concurrency: int | None = None,
    ) -> None:
        if not api_key:
            raise ProviderConfigurationError("Falta OPENAI_API_KEY")

        self.model = model
        self.aclient = AsyncOpenAI(api_key=api_key)
        self._semaphore = asyncio.Semaphore(max_concurrency or settings.max_concurrency)
        logger.info("OpenAIProvider inicializado (model=%s).", self.model)

    @staticmethod
    def _map_exception(exc: Exception) -> Exception:
        """Clasifica errores del SDK en no reintentables (config/input) vs transitorios (C3)."""
        if isinstance(
            exc,
            (
                ProviderConfigurationError,
                InvalidRequestError,
                RateLimitError,
                ProviderTimeoutError,
                TransientProviderError,
            ),
        ):
            return exc

        if isinstance(exc, (TypeError, ValueError)):
            return InvalidRequestError(str(exc))

        text = str(exc).lower()
        if "429" in text or "rate limit" in text or "resource exhausted" in text:
            return RateLimitError(str(exc))
        if "timeout" in text or "timed out" in text:
            return ProviderTimeoutError(str(exc))
        if "401" in text or "403" in text or "api key" in text:
            return ProviderConfigurationError(str(exc))
        if "400" in text or "invalid_request_error" in text:
            return InvalidRequestError(str(exc))
        return TransientProviderError(str(exc))

    @staticmethod
    def _normalize_tools(
        function_declarations: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]] | None:
        """Traduce las declaraciones JSON Schema del registry al formato de OpenAI."""
        if not function_declarations:
            return None
        return [
            {
                "type": "function",
                "name": declaration["name"],
                "description": declaration["description"],
                "parameters": declaration["parameters"],
            }
            for declaration in function_declarations
        ]

    @staticmethod
    def _build_input(
        prompt: str,
        tool_results: list[ToolResult] | None = None,
        history: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Construye la lista `input` para Responses API preservando historial y observaciones."""
        items: list[dict[str, Any]] = []

        if history:
            for msg in history:
                role = msg.get("role", "user")
                openai_role = "assistant" if role in ("assistant", "model") else "user"
                content = msg.get("content", "")
                if content:
                    items.append({"role": openai_role, "content": str(content)})

        items.append({"role": "user", "content": prompt})

        if tool_results:
            observations = []
            for result in tool_results:
                dumped = result.model_dump()
                meta = dict(dumped.get("metadata") or {})
                meta.pop("model_content", None)
                dumped["metadata"] = meta
                observations.append(dumped)

            items.append(
                {
                    "role": "user",
                    "content": (
                        "Resultados de las herramientas ejecutadas "
                        "(observaciones para continuar el proceso):\n"
                        + json.dumps(observations, ensure_ascii=False, default=str)
                    ),
                }
            )

        return items

    @staticmethod
    def _usage(response: Any) -> tuple[int, int]:
        """Extrae tokens de entrada y salida de Responses API."""
        usage = getattr(response, "usage", None)
        input_tokens = getattr(usage, "input_tokens", None)
        if input_tokens is None:
            input_tokens = getattr(usage, "prompt_tokens", 0)

        output_tokens = getattr(usage, "output_tokens", None)
        if output_tokens is None:
            output_tokens = getattr(usage, "completion_tokens", 0)

        return int(input_tokens or 0), int(output_tokens or 0)

    def _normalize(self, response: Any, started: float) -> GenerationResult:
        """Traduce la respuesta de OpenAI a un GenerationResult de dominio."""
        input_tokens, output_tokens = self._usage(response)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)

        tool_call = next(
            (item for item in getattr(response, "output", []) if item.type == "function_call"),
            None,
        )

        if tool_call:
            raw_args = tool_call.arguments
            parsed_args = (
                json.loads(raw_args)
                if isinstance(raw_args, str)
                else dict(raw_args or {})
            )
            return GenerationResult(
                executed=True,
                tool_name=tool_call.name,
                tool_arguments=parsed_args,
                model=self.model,
                provider="openai",
                latency_ms=latency_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                final_text=None,
            )

        return GenerationResult(
            executed=False,
            tool_name=None,
            tool_arguments=None,
            model=self.model,
            provider="openai",
            latency_ms=latency_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            final_text=response.output_text,
        )

    def count_tokens(self, text: str) -> int:
        """Calcula la cantidad exacta de tokens usando tiktoken localmente."""
        text = str(text)
        if not text:
            return 0
        try:
            encoding = tiktoken.encoding_for_model(self.model)
        except KeyError:
            encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text))

    @aretry_backoff(
        max_retries=settings.max_retries,
        base_delay_seconds=settings.retry_base_delay_seconds,
        timeout_seconds=settings.request_timeout_seconds,
    )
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
        """Invoca OpenAI de forma asíncrona con delimitación de prompt, semáforo y retries selectivos."""
        wrapped_prompt = wrap_user_message(prompt)
        tools = self._normalize_tools(available_tools)
        input_items = self._build_input(
            prompt=wrapped_prompt,
            tool_results=tool_results,
            history=history,
        )
        validated_temp = validate_temperature(temperature)

        started = time.perf_counter()
        try:
            async with self._semaphore:
                response = await self.aclient.responses.parse(
                    model=self.model,
                    instructions=system,
                    store=False,
                    input=input_items,
                    temperature=validated_temp,
                    max_output_tokens=max_output_tokens,
                    tools=tools,
                )
            return self._normalize(response, started)
        except Exception as exc:
            raise self._map_exception(exc) from exc

    async def aclose(self) -> None:
        """Cierra la sesión HTTP asíncrona de OpenAI."""
        await self.aclient.close()


# Alias de compatibilidad
OpenAIClient = OpenAIProvider