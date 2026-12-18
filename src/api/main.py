from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.agent.hitl.postgres_store import PostgresCheckpointStore
from src.agent.llm import FakeProvider, GeminiProvider, LLMProvider, OpenAIProvider
from src.agent.memory.persistent import PostgresMemoryStore
from src.agent.memory.working import InMemoryDataStore
from src.agent.observability import PostgresAuditStore, compute_text_version
from src.agent.skills import SKILL_DIR, SkillLoader
from src.agent.tools import build_default_policy, build_default_registry
from src.agent.tools.artifact_handlers import DEFAULT_ARTIFACTS_DIR
from src.api.auth import ensure_seed_users
from src.api.routers import (
    artifacts,
    auth,
    health,
    observability,
    runs,
    threads,
)
from src.api.services.agent_service import AgentAppService
from src.api.services.artifact_service import ArtifactService
from src.api.services.observability_service import ObservabilityService
from src.api.services.run_manager import RunQueueManager
from src.prompts.system_prompt import agent_skills_system_prompt
from src.settings import Settings, settings as default_settings
from src.utils.database import create_db_pool, inspect_db_pool_permissions

logger = logging.getLogger(__name__)


def _build_available_providers(cfg: Settings) -> dict[str, LLMProvider]:
    """Instancia una única vez los adaptadores LLM configurados para reutilizar conexiones HTTP."""
    providers: dict[str, LLMProvider] = {}

    if cfg.api_key_value("GEMINI"):
        providers["GEMINI"] = GeminiProvider(
            api_key=cfg.api_key_value("GEMINI"),
            model=cfg.gemini_default_model,
            max_concurrency=cfg.max_concurrency,
        )
    if cfg.api_key_value("OPENAI"):
        providers["OPENAI"] = OpenAIProvider(
            api_key=cfg.api_key_value("OPENAI"),
            model=cfg.openai_default_model,
            max_concurrency=cfg.max_concurrency,
        )
    if cfg.default_provider == "FAKE" or (cfg.app_env == "testing" and not providers):
        providers["FAKE"] = FakeProvider(model=f"fake:{cfg.gemini_default_model}")

    return providers


def _ensure_artifact_dirs(cfg: Settings) -> None:
    """Garantiza que existan los directorios de artefactos y gráficos antes de exponer /health/ready."""
    artifacts_root = Path(cfg.artifacts_dir or DEFAULT_ARTIFACTS_DIR)
    artifacts_root.mkdir(parents=True, exist_ok=True)
    if cfg.charts_dir is not None:
        Path(cfg.charts_dir).mkdir(parents=True, exist_ok=True)


def create_app(cfg: Settings = default_settings) -> FastAPI:
    """Factory de la aplicación FastAPI con ciclo de vida compartido y routers de dominio."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _ensure_artifact_dirs(cfg)

        ro_pool = await asyncio.to_thread(create_db_pool, True)
        rw_pool = await asyncio.to_thread(create_db_pool, False)
        providers: dict[str, LLMProvider] = {}
        run_manager = RunQueueManager(
            max_concurrent_runs=cfg.api_max_concurrent_runs,
            event_ttl_seconds=cfg.api_run_event_ttl_seconds,
        )

        try:
            ro_perms = await asyncio.to_thread(
                inspect_db_pool_permissions,
                ro_pool,
                "northwind",
            )
            await asyncio.to_thread(ensure_seed_users, rw_pool, cfg)

            providers = _build_available_providers(cfg)
            system_prompt = agent_skills_system_prompt(SKILL_DIR)
            prompt_version = compute_text_version(system_prompt, prefix=cfg.prompt_version)

            skill_loaders = [SkillLoader(SKILL_DIR)]
            registry = build_default_registry(timeout_s=cfg.tool_default_timeout_s)
            policy = build_default_policy(
                expected_ro_user=cfg.db_ro_user,
                hitl_max_estimated_latency_ms=2000.0,
                hitl_max_estimated_rows=500,
                hitl_max_execution_timeout_s=5.0,
                cost_to_ms_factor=0.2,
            )
            working_store = InMemoryDataStore(
                max_datasets_per_session=cfg.working_memory_max_datasets_per_session,
                max_sessions=cfg.working_memory_max_sessions,
                ttl_seconds=cfg.working_memory_ttl_seconds,
            )
            checkpoint_store = PostgresCheckpointStore(pool=rw_pool, schema="agent_app")
            memory_store = PostgresMemoryStore(pool=rw_pool, schema="agent_memory")
            audit_store = PostgresAuditStore(pool=rw_pool, schema="agent_audit")
            artifact_service = ArtifactService(pool=rw_pool, cfg=cfg, schema="agent_app")
            observability_service = ObservabilityService(
                pool=rw_pool,
                obs_schema="agent_observability",
                audit_schema="agent_audit",
            )
            agent_service = AgentAppService(
                cfg=cfg,
                ro_pool=ro_pool,
                rw_pool=rw_pool,
                ro_perms=ro_perms,
                providers=providers,
                system_prompt=system_prompt,
                prompt_version=prompt_version,
                skill_loaders=skill_loaders,
                registry=registry,
                policy=policy,
                working_store=working_store,
                checkpoint_store=checkpoint_store,
                memory_store=memory_store,
                audit_store=audit_store,
                artifact_service=artifact_service,
                run_manager=run_manager,
            )

            app.state.settings = cfg
            app.state.ro_pool = ro_pool
            app.state.write_pool = rw_pool
            app.state.providers = providers
            app.state.run_manager = run_manager
            app.state.artifact_service = artifact_service
            app.state.observability_service = observability_service
            app.state.agent_service = agent_service

            logger.info(
                "API Northwind inicializada (env=%s, providers=%s, max_concurrent_runs=%d).",
                cfg.app_env,
                list(providers.keys()),
                cfg.api_max_concurrent_runs,
            )
            yield
        finally:
            await run_manager.shutdown()
            for provider in providers.values():
                try:
                    await provider.aclose()
                except Exception as exc:
                    logger.warning("Error cerrando proveedor LLM: %s", exc)
            ro_pool.close()
            rw_pool.close()

    app = FastAPI(
        title="Northwind Analyst Agent API",
        version="1.0.0",
        description=(
            "Frontera HTTP de producción para el agente analítico Northwind: "
            "hilos persistentes, streaming SSE en vivo, supervisión HITL (C11) "
            "y observabilidad/auditoría (C15)."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins_list(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(threads.router)
    app.include_router(runs.router)
    app.include_router(artifacts.router)
    app.include_router(observability.router)

    return app


app = create_app()