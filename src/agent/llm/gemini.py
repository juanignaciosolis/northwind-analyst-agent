from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, TYPE_CHECKING

from google import genai
from google.genai import types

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


def _sanitize_metadata_for_gemini(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Elimina `model_content` y garantiza que `metadata` sea 100% serializable a JSON."""
    clean = {k: v for k, v in (metadata or {}).items() if k != "model_content"}
    return json.loads(json.dumps(clean, ensure_ascii=False, default=str))


class GeminiProvider:
    """Adaptador asíncrono para Google GenAI SDK con Function Calling y concurrencia acotada (C3/C9)."""

    def __init__(
        self,
        api_key: str | None,
        model: str,
        *,
        max_concurrency: int | None = None,
    ) -> None:
        if not api_key:
            raise ProviderConfigurationError("Falta GEMINI_API_KEY")

        self.model = model
        self.client = genai.Client(api_key=api_key)
        self._semaphore = asyncio.Semaphore(max_concurrency or settings.max_concurrency)
        logger.info("GeminiProvider inicializado (model=%s).", self.model)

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
        if "401" in text or "403" in text or "api key" in text or "permission denied" in text:
            return ProviderConfigurationError(str(exc))
        if "400" in text or "invalid_argument" in text or "invalid request" in text:
            return InvalidRequestError(str(exc))
        return TransientProviderError(str(exc))

    @staticmethod
    def _config(
        system: str | None,
        temperature: float,
        max_output_tokens: int | None,
        available_tools: list[dict[str, Any]] | None = None,
    ) -> types.GenerateContentConfig:
        """Construye la configuración de generación y declaraciones de tools para Gemini."""
        validated_temp = validate_temperature(temperature)
        kwargs: dict[str, Any] = {
            "system_instruction": system,
            "temperature": validated_temp,
            "max_output_tokens": max_output_tokens,
            "thinking_config": types.ThinkingConfig(thinking_budget=0),
        }

        if available_tools is not None:
            declarations = [
                types.FunctionDeclaration(
                    name=item["name"],
                    description=item["description"],
                    parameters_json_schema=item["parameters"],
                )
                for item in available_tools
            ]
            kwargs["tools"] = [types.Tool(function_declarations=declarations)]
            kwargs["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(
                disable=True
            )

        return types.GenerateContentConfig(**kwargs)

    @staticmethod
    def _build_contents(
        prompt: str,
        history: list[dict[str, Any]] | None = None,
        tool_results: list[ToolResult] | None = None,
    ) -> list[types.Content]:
        """Ensambla historial, turno actual y observaciones de tools en formato Gemini."""
        contents: list[types.Content] = []

        if history:
            for msg in history:
                role = msg.get("role", "user")
                gemini_role = "model" if role in ("assistant", "model") else "user"
                content_text = msg.get("content", "")
                if content_text:
                    contents.append(
                        types.Content(
                            role=gemini_role,
                            parts=[types.Part.from_text(text=str(content_text))],
                        )
                    )

        contents.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=prompt)],
            )
        )

        if not tool_results:
            return contents

        for tr in tool_results:
            tool_name = tr.metadata.get("name")
            tool_args = tr.metadata.get("arguments", {})
            original_content = tr.metadata.get("model_content")

            if original_content is not None:
                # Conserva role='model' y firmas originales de Gemini
                contents.append(original_content)
            else:
                contents.append(
                    types.Content(
                        role="model",
                        parts=[
                            types.Part.from_function_call(
                                name=tool_name,
                                args=tool_args,
                            )
                        ],
                    )
                )

            contents.append(
                types.Content(
                    role="tool",
                    parts=[
                        types.Part.from_function_response(
                            name=tool_name,
                            response={
                                "ok": tr.ok,
                                "content": tr.content,
                                "metadata": _sanitize_metadata_for_gemini(tr.metadata),
                            },
                        )
                    ],
                )
            )

        return contents

    @staticmethod
    def _usage(response: Any) -> tuple[int, int]:
        """Extrae tokens de entrada y salida de los metadatos de respuesta."""
        usage = getattr(response, "usage_metadata", None)
        return (
            int(getattr(usage, "prompt_token_count", 0) or 0),
            int(getattr(usage, "candidates_token_count", 0) or 0),
        )

    def _normalize(self, response: Any, started: float) -> GenerationResult:
        """Traduce la respuesta cruda del SDK a un GenerationResult de dominio."""
        input_tokens, output_tokens = self._usage(response)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)

        candidate_content = (
            response.candidates[0].content
            if getattr(response, "candidates", None)
            else None
        )
        parts = (
            candidate_content.parts
            if candidate_content is not None and candidate_content.parts
            else []
        )

        function_call = next(
            (part.function_call for part in parts if getattr(part, "function_call", None)),
            None,
        )

        if function_call is None:
            return GenerationResult(
                executed=True,
                tool_name=None,
                tool_arguments=None,
                model_content=candidate_content,
                model=self.model,
                provider="gemini",
                latency_ms=latency_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                final_text=response.text,
            )

        return GenerationResult(
            executed=True,
            tool_name=function_call.name,
            tool_arguments=dict(function_call.args or {}),
            model_content=candidate_content,
            model=self.model,
            provider="gemini",
            latency_ms=latency_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        )

    def count_tokens(self, text: str) -> int:
        """Calcula la cantidad de tokens usando el endpoint oficial de Gemini."""
        text = str(text)
        if not text:
            return 0
        try:
            response = self.client.models.count_tokens(
                model=self.model,
                contents=text,
            )
            return int(response.total_tokens)
        except Exception as exc:
            raise self._map_exception(exc) from exc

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
        """Invoca Gemini de forma asíncrona con delimitación de prompt, semáforo y retries selectivos."""
        wrapped_prompt = wrap_user_message(prompt)
        contents = self._build_contents(
            prompt=wrapped_prompt,
            history=history,
            tool_results=tool_results,
        )
        config = self._config(system, temperature, max_output_tokens, available_tools)

        started = time.perf_counter()
        try:
            async with self._semaphore:
                response = await self.client.aio.models.generate_content(
                    model=self.model,
                    contents=contents,
                    config=config,
                )
            return self._normalize(response, started)
        except Exception as exc:
            raise self._map_exception(exc) from exc

    async def aclose(self) -> None:
        """Cierra el cliente asíncrono de Google GenAI si está abierto."""
        aio_client = getattr(self.client, "aio", None)
        if aio_client is not None and hasattr(aio_client, "aclose"):
            await aio_client.aclose()


# Alias de compatibilidad
GeminiClient = GeminiProvider