"""Application settings loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_env: Literal["development", "test", "production"] = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"
    uvicorn_workers: int = 1

    # PostgreSQL (source of truth)
    database_url: str = "postgresql+asyncpg://ticketing:ticketing@localhost:5432/ticketing"
    db_pool_size: int = 5
    db_max_overflow: int = 0
    db_pool_timeout: int = 30

    # Redis (fast-path seat holds)
    redis_url: str = "redis://localhost:6379/0"
    hold_ttl_ms: int = 600_000  # 10 minutes

    # Background expiry job
    expiry_job_enabled: bool = True
    expiry_job_interval_seconds: int = 30

    # Payment stub (deterministic fake provider)
    payment_stub_mode: Literal["success", "slow", "timeout", "fail"] = "success"
    payment_stub_latency_ms: int = 15
    payment_stub_timeout_after_charge: bool = True
    allow_payment_fault_headers: bool = True

    # Seed defaults
    seed_event_name: str = "Midnight Symphony Launch"
    seed_event_venue: str = "Grand Hall (2,000 seats)"
    seed_event_price_cents: int = 7500
    seed_seat_count: int = 2000


@lru_cache
def get_settings() -> Settings:
    return Settings()
