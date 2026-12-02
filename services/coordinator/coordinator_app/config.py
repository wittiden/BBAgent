from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="COORDINATOR_",
        env_file=".env",
        extra="ignore",
    )

    db_url: str = Field(
        default="postgresql+psycopg://coordinator:coordinator_dev@127.0.0.1:5432/coordinator"
    )
    kafka_bootstrap: str = Field(default="127.0.0.1:19092")
    kafka_group_id: str = Field(default="bbagent-coordinator")
    rabbitmq_url: str = Field(default="amqp://guest:guest@127.0.0.1:5672//")

    agent_url: str = Field(default="http://127.0.0.1:8080")
    agent_service_token: str = Field(default="test-token")
    agent_timeout_seconds: float = Field(default=35.0, ge=0.5, le=120.0)
    agent_max_retries: int = Field(default=2, ge=0, le=5)
    agent_retry_backoff_seconds: float = Field(default=1.0, ge=0.0, le=30.0)

    max_steps_per_run: int = Field(default=12, ge=1, le=20)
    max_run_prompt_chars: int = Field(default=256000, ge=1000, le=2000000)
    run_deadline_seconds: int = Field(default=120, ge=10, le=600)
    command_timeout_seconds: int = Field(default=25, ge=2, le=120)
    max_run_model_units: int = Field(default=512000, ge=35000, le=3500000)

    @field_validator("db_url")
    @classmethod
    def _enforce_postgres_db_url(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or stripped.lower().startswith("sqlite"):
            raise ValueError("SQLite is not supported; db_url must be a PostgreSQL DSN")
        if stripped.startswith("postgresql://"):
            return stripped.replace("postgresql://", "postgresql+psycopg://", 1)
        if stripped.startswith("postgres://"):
            return stripped.replace("postgres://", "postgresql+psycopg://", 1)
        if not stripped.startswith("postgresql+psycopg://"):
            raise ValueError("db_url must use postgresql+psycopg:// (or postgresql://)")
        return stripped

    ui_commands_topic: str = Field(default="ui.commands")
    ui_events_topic: str = Field(default="ui.events")
    agent_events_topic: str = Field(default="agent.events")
    bank_commands_topic: str = Field(default="bank.commands")
    bank_events_topic: str = Field(default="bank.events")
    knowledge_commands_topic: str = Field(default="knowledge.commands")
    knowledge_events_topic: str = Field(default="knowledge.events")
    dlq_topic: str = Field(default="coordinator.dlq")

    celery_queue: str = Field(default="ai.steps")
    outbox_batch_size: int = Field(default=100, ge=1, le=500)
    poll_interval_seconds: float = Field(default=0.25, ge=0.05, le=5.0)
    stale_step_timeout_seconds: int = Field(default=90, ge=10, le=600)
    log_level: str = Field(default="INFO")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
