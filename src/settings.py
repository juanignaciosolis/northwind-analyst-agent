from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent

AppEnv = Literal["development", "testing", "production"]
ProviderName = Literal["GEMINI", "OPENAI", "FAKE"]

_DEFAULT_DEV_JWT_SECRET = "dev-insecure-jwt-secret-change-in-production"


class Settings(BaseSettings):
    """Configuración centralizada y validada de la aplicación (C3/C14)."""

    model_config = SettingsConfigDict(
        extra="ignore",
        case_sensitive=False,
        env_file_encoding="utf-8",
        env_file=BASE_DIR / ".env",
    )

    # Entorno y proveedor LLM
    app_env: AppEnv = "development"
    default_provider: ProviderName = "GEMINI"
    gemini_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    gemini_default_model: str = "gemini-3.1-flash-lite"
    openai_default_model: str = "gpt-4o-mini"

    # PostgreSQL (administrativo para memoria, observabilidad, auditoría, evals y app)
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "Northwind"
    db_user: str = "postgres"
    db_password: SecretStr | None = None

    # PostgreSQL (solo lectura para consultas analíticas sobre northwind)
    db_ro_user: str = "northwind_readonly"
    db_ro_password: SecretStr | None = None

    # Pool de conexiones (dimensionado para múltiples usuarios concurrentes)
    db_pool_min_connections: int = 2
    db_pool_max_connections: int = 20
    db_pool_timeout_seconds: int = 30

    # Artefactos y reportes
    charts_dir: Path | None = None
    artifacts_dir: Path | None = None
    report_logo_path: Path | None = None
    report_max_blocks: int = 6

    # Resiliencia, timeouts y concurrencia (C3)
    request_timeout_seconds: float = Field(default=20.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=8)
    retry_base_delay_seconds: float = Field(default=0.25, ge=0)
    max_concurrency: int = Field(default=3, ge=1, le=32)
    history_max_turns: int = Field(default=6, ge=1, le=50)

    # Presupuesto y tarifas de referencia (USD por millón de tokens)
    budget: float = Field(default=1.27, ge=0)
    gemini_input_usd_per_million: float = Field(default=0.25, ge=0)
    gemini_output_usd_per_million: float = Field(default=1.50, ge=0)
    openai_input_usd_per_million: float = Field(default=0.15, ge=0)
    openai_output_usd_per_million: float = Field(default=0.60, ge=0)

    # Observabilidad, auditoría y versionado (C15)
    observability_enabled: bool = True
    observability_capture_content: bool = True
    policy_version: str = "v1"
    prompt_version: str = "v1"
    code_version: str = "local"

    # Juez LLM opcional para evals
    gemini_judge_model: str = "gemini-2.5-pro"
    gemini_judge_input_usd_per_million: float | None = Field(default=None, ge=0)
    gemini_judge_output_usd_per_million: float | None = Field(default=None, ge=0)

    # Presupuesto de contexto, tools y HITL
    tool_default_timeout_s: float = Field(default=30.0, gt=0)
    context_keep_last_messages: int = Field(default=10, ge=1, le=100)
    context_total_budget_tokens: int = Field(default=16000, gt=1000)
    context_reserve_output_tokens: int = Field(default=1500, ge=100)
    hitl_approved_timeout_s: float = Field(default=30.0, gt=0)

    # API HTTP, Autenticación y Cola de Concurrencia (C14)
    api_host: str = "0.0.0.0"
    api_port: int = Field(default=8000, ge=1, le=65535)
    api_base_url: str = "http://localhost:8000"
    api_cors_origins: str = "*"
    api_max_concurrent_runs: int = Field(default=6, ge=1, le=64)
    api_run_event_ttl_seconds: int = Field(default=1800, ge=60)
    jwt_secret_key: SecretStr = Field(default=SecretStr(_DEFAULT_DEV_JWT_SECRET))
    jwt_algorithm: str = "HS256"
    jwt_expiration_minutes: int = Field(default=720, ge=5)

    # Límites de Working Memory en RAM para uso multiusuario
    working_memory_max_datasets_per_session: int = Field(default=20, ge=1, le=200)
    working_memory_max_sessions: int = Field(default=100, ge=1, le=5000)
    working_memory_ttl_seconds: int = Field(default=3600, ge=60)

    # Credenciales iniciales (seed idempotente en arranque de API)
    seed_admin_username: str = "admin"
    seed_admin_password: SecretStr = Field(default=SecretStr("admin123"))
    seed_demo_username: str = "analista"
    seed_demo_password: SecretStr = Field(default=SecretStr("northwind123"))

    @field_validator("default_provider", mode="before")
    @classmethod
    def _normalize_provider(cls, value: str) -> str:
        """Normaliza el nombre del proveedor a mayúsculas."""
        return str(value).strip().upper()

    @model_validator(mode="after")
    def validate_db_credentials(self) -> "Settings":
        """Verifica credenciales de PostgreSQL fuera de entornos de prueba."""
        if self.app_env == "testing":
            return self
        if not self.db_host:
            raise ValueError("Se requiere DB_HOST")
        if not self.db_user:
            raise ValueError("Se requiere DB_USER")
        if not self.db_password:
            raise ValueError("Se requiere DB_PASSWORD")
        if not self.db_name:
            raise ValueError("Se requiere DB_NAME")
        if not self.db_port:
            raise ValueError("Se requiere DB_PORT")
        return self

    @model_validator(mode="after")
    def validate_live_mode(self) -> "Settings":
        """Impide activar un proveedor cloud sin su API key configurada."""
        if self.app_env == "testing" or self.default_provider == "FAKE":
            return self
        if self.default_provider == "GEMINI" and self.gemini_api_key is None:
            raise ValueError("DEFAULT_PROVIDER=GEMINI requiere GEMINI_API_KEY")
        if self.default_provider == "OPENAI" and self.openai_api_key is None:
            raise ValueError("DEFAULT_PROVIDER=OPENAI requiere OPENAI_API_KEY")
        return self

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """Exige definir JWT_SECRET_KEY propio cuando APP_ENV=production."""
        if (
            self.app_env == "production"
            and self.jwt_secret_key.get_secret_value() == _DEFAULT_DEV_JWT_SECRET
        ):
            raise ValueError(
                "APP_ENV=production requiere configurar una JWT_SECRET_KEY segura."
            )
        return self

    @classmethod
    def from_env(cls, env_path: str | Path | None = None) -> "Settings":
        """Carga una instancia de Settings desde un archivo .env específico."""
        path = Path(env_path) if env_path is not None else None
        values = {"_env_file": path} if path is not None and path.exists() else {}
        return cls(**values)

    def gemini_api_key_value(self) -> str | None:
        """Devuelve el valor en texto plano de GEMINI_API_KEY."""
        return self.gemini_api_key.get_secret_value() if self.gemini_api_key else None

    def api_key_value(self, provider: str | None = None) -> str | None:
        """Devuelve la API key correspondiente al proveedor solicitado."""
        target = (provider or self.default_provider).upper()
        if target == "GEMINI":
            return self.gemini_api_key.get_secret_value() if self.gemini_api_key else None
        if target == "OPENAI":
            return self.openai_api_key.get_secret_value() if self.openai_api_key else None
        return None

    def get_db_password(self) -> str | None:
        """Devuelve la contraseña administrativa de PostgreSQL."""
        return self.db_password.get_secret_value() if self.db_password else None

    def get_db_ro_password(self) -> str | None:
        """Devuelve la contraseña del usuario de solo lectura de PostgreSQL."""
        return self.db_ro_password.get_secret_value() if self.db_ro_password else None

    def jwt_secret_value(self) -> str:
        """Devuelve la clave secreta para firma de tokens JWT."""
        return self.jwt_secret_key.get_secret_value()

    def seed_admin_password_value(self) -> str:
        """Devuelve la contraseña inicial del usuario administrador."""
        return self.seed_admin_password.get_secret_value()

    def seed_demo_password_value(self) -> str:
        """Devuelve la contraseña inicial del usuario analista demo."""
        return self.seed_demo_password.get_secret_value()

    def cors_origins_list(self) -> list[str]:
        """Convierte API_CORS_ORIGINS (separado por comas) en lista de orígenes."""
        raw = self.api_cors_origins.strip()
        if not raw or raw == "*":
            return ["*"]
        return [origin.strip() for origin in raw.split(",") if origin.strip()]

    def safe_dict(self) -> dict:
        """Devuelve la configuración apta para logs sin exponer credenciales."""
        secret_fields = {
            "gemini_api_key",
            "openai_api_key",
            "db_password",
            "db_ro_password",
            "jwt_secret_key",
            "seed_admin_password",
            "seed_demo_password",
        }
        data = self.model_dump(exclude=secret_fields)
        for field_name in secret_fields:
            data[field_name] = "***configurada***" if getattr(self, field_name) else None
        return data


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Devuelve la instancia singleton de configuración validada."""
    return Settings()


# Instancia por defecto para compatibilidad con imports existentes
settings = get_settings()