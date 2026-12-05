"""Application settings, loaded from the environment (and an optional .env file).

Secrets (OPENAI_API_KEY, API_KEYS) are only ever read from the environment; they are
never logged, persisted or returned by the API.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.domain.enums import RiskLevel

PRODUCTION_MIN_KEY_CHARS = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    log_json: bool = True

    # --- persistence -------------------------------------------------------------------
    database_url: str = "postgresql+asyncpg://agent:agent@localhost:5434/agent"
    database_echo: bool = False
    # Empty -> in-process fallback (single instance only; see docs/architecture/system-design.md).
    redis_url: str = ""
    seed_demo_data: bool = False

    # --- LLM ---------------------------------------------------------------------------
    llm_provider: Literal["mock", "openai"] = "mock"
    openai_api_key: SecretStr | None = None
    openai_base_url: str | None = None
    openai_model: str = "gpt-4.1-mini"
    llm_timeout_s: float = Field(default=30.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_temperature: float = Field(default=0.0, ge=0, le=2)
    # JSON object {"model": {"input": usd_per_1m, "output": usd_per_1m}}, merged over defaults.
    llm_pricing_overrides: dict[str, dict[str, float]] = Field(default_factory=dict)

    # --- agent limits ------------------------------------------------------------------
    agent_max_iterations: int = Field(default=12, ge=1, le=100)
    agent_max_tool_calls: int = Field(default=20, ge=1, le=200)
    agent_execution_timeout_s: float = Field(default=300.0, gt=0)
    agent_loop_max_repeats: int = Field(default=2, ge=1, le=10)
    agent_max_invalid_actions: int = Field(default=3, ge=1, le=20)
    agent_max_instruction_chars: int = Field(default=2000, ge=50, le=20000)
    execution_mode: Literal["background", "inline"] = "background"

    # --- tool policy -------------------------------------------------------------------
    ticket_risk_level: RiskLevel = RiskLevel.MEDIUM
    approval_min_risk: RiskLevel = RiskLevel.MEDIUM
    allow_self_approval: bool = True
    approval_ttl_minutes: int = Field(default=24 * 60, ge=1)
    delay_threshold_days: int = Field(default=5, ge=1, le=365)
    tool_max_retries: int = Field(default=2, ge=0, le=5)
    disabled_tools: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- security ----------------------------------------------------------------------
    # Comma-separated "subject:role:key" triples, e.g. "ana:operator:xxxx,ben:approver:yyyy".
    api_keys: SecretStr = SecretStr("")
    rate_limit_per_minute: int = Field(default=30, ge=1)
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Prometheus /metrics is unauthenticated; turn it off where the API is public.
    expose_metrics: bool = True

    # --- web console -------------------------------------------------------------------
    # Directory with the built React console (index.html + assets). Empty -> API only.
    # The Docker image sets it; in docker-compose nginx serves the console instead.
    static_dir: str = ""

    # --- memory ------------------------------------------------------------------------
    memory_retention_days: int = Field(default=30, ge=1, le=3650)

    @field_validator("disabled_tools", "cors_origins", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("database_url", mode="after")
    @classmethod
    def _asyncpg_url(cls, value: str) -> str:
        """Accept the URLs hosted PostgreSQL providers hand out (Neon, Render, Supabase).

        `postgres://` and `postgresql://` get the asyncpg driver; libpq-only query
        parameters are translated (`sslmode` -> `ssl`) or dropped (`channel_binding`),
        because asyncpg rejects them.
        """
        scheme, sep, rest = value.partition("://")
        if not sep or scheme not in {"postgres", "postgresql", "postgresql+asyncpg"}:
            return value
        base, _, query = rest.partition("?")
        params: list[str] = []
        for pair in filter(None, query.split("&")):
            key, _, val = pair.partition("=")
            if key == "channel_binding":
                continue
            params.append(f"ssl={val}" if key == "sslmode" else pair)
        url = f"postgresql+asyncpg://{base}"
        return f"{url}?{'&'.join(params)}" if params else url

    @model_validator(mode="after")
    def _production_guards(self) -> Self:
        """Refuse to start in production with settings that are only safe locally."""
        if self.app_env != "production":
            return self
        keys = [
            item.strip().split(":", 2)
            for item in self.api_keys.get_secret_value().split(",")
            if item.strip()
        ]
        if not keys:
            raise ValueError("APP_ENV=production requires API_KEYS")
        for parts in keys:
            key = parts[2] if len(parts) == 3 else ""
            if key.startswith("local-demo-"):
                raise ValueError("APP_ENV=production refuses the local demo API keys")
            if len(key) < PRODUCTION_MIN_KEY_CHARS:
                raise ValueError(
                    f"APP_ENV=production needs API keys of at least {PRODUCTION_MIN_KEY_CHARS} "
                    "characters"
                )
        if self.llm_provider == "openai" and not self.openai_configured:
            raise ValueError("LLM_PROVIDER=openai requires OPENAI_API_KEY")
        return self

    @property
    def openai_configured(self) -> bool:
        return bool(self.openai_api_key and self.openai_api_key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
