from __future__ import annotations

from src.agent.llm.contract import GenerationResult, LLMProvider
from src.agent.llm.fake import FakeLLMProvider, FakeProvider
from src.agent.llm.gemini import GeminiClient, GeminiProvider
from src.agent.llm.openai import OpenAIClient, OpenAIProvider
from src.settings import Settings, settings as default_settings


def build_provider(app_settings: Settings = default_settings) -> LLMProvider:
    """Instancia el adaptador LLM configurado en Settings (GEMINI, OPENAI o FAKE)."""
    provider_name = str(getattr(app_settings, "default_provider", "FAKE")).upper()

    if provider_name == "GEMINI":
        return GeminiProvider(
            api_key=app_settings.api_key_value("GEMINI"),
            model=app_settings.gemini_default_model,
            max_concurrency=app_settings.max_concurrency,
        )
    if provider_name == "OPENAI":
        return OpenAIProvider(
            api_key=app_settings.api_key_value("OPENAI"),
            model=app_settings.openai_default_model,
            max_concurrency=app_settings.max_concurrency,
        )
    return FakeProvider(model=f"fake:{app_settings.gemini_default_model}")


__all__ = [
    "build_provider",
    "LLMProvider",
    "GenerationResult",
    "GeminiProvider",
    "GeminiClient",
    "OpenAIProvider",
    "OpenAIClient",
    "FakeProvider",
    "FakeLLMProvider",
]