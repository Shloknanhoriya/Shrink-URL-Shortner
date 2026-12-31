"""Application configuration using pydantic-settings."""

from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = "postgresql://postgres:postgres@localhost:5432/shortener"
    db_pool_min: int = 5
    db_pool_max: int = 20

    # Redis
    redis_url: str = "redis://localhost:6379/0"
    redis_pool_max: int = 50

    # App
    base_url: str | None = None
    port: int = 8000
    environment: str = "development"
    log_format: str = "text"  # "json" for structured logs

    # Security
    cors_origins: str = "http://localhost:3000,http://localhost:5173"
    body_limit_mb: int = 1
    rate_limit_rps: int = 100
    rate_limit_burst: int = 200

    # Cache
    cache_ttl_seconds: int = 300
    negative_cache_ttl_seconds: int = 30

    # Analytics
    analytics_batch_size: int = 1000
    analytics_flush_interval_seconds: int = 5
    # Sweep for orphaned click batches (flusher died mid-flight, claim marker
    # expired) while the worker keeps running, not only at startup.
    analytics_recovery_interval_seconds: int = 60
    # Run the click-flush loop inside the API process. Disable when a dedicated
    # worker container handles flushing (see compose.yaml).
    analytics_worker_enabled: bool = True

    # Frontend
    frontend_dist: Path = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"

    # Code generation
    alphabet: str = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    legacy_code_length: int = 6
    new_code_length: int = 7
    sequence_start: int = 62**6  # 62^6 = 56,800,235,584 - first 7-char code


@lru_cache
def get_settings() -> Settings:
    return Settings()