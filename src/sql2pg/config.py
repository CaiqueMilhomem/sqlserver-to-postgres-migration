"""Runtime configuration loaded from environment variables and an optional .env file."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    """All settings have defaults matching docker-compose.yml, so .env is optional."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    mssql_host: str = "localhost"
    mssql_port: int = 1433
    mssql_user: str = "sa"
    mssql_password: str = "LocalDev_Passw0rd!"
    mssql_database: str = "sales"

    pg_host: str = "localhost"
    pg_port: int = 5432
    pg_user: str = "postgres"
    pg_password: str = "postgres"
    pg_database: str = "sales"
    pg_schema: str = "public"

    batch_size: int = Field(default=10_000, ge=1, le=1_000_000)
    seed_scale: float = Field(default=1.0, gt=0)
    sample_size: int = Field(default=200, ge=1)
    reports_dir: str = "reports"

    log_format: Literal["console", "json"] = "console"
    log_level: str = "INFO"

    def mssql_url(self, database: str | None = None) -> URL:
        return URL.create(
            "mssql+pymssql",
            username=self.mssql_user,
            password=self.mssql_password,
            host=self.mssql_host,
            port=self.mssql_port,
            database=database if database is not None else self.mssql_database,
        )

    def pg_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.pg_user,
            password=self.pg_password,
            host=self.pg_host,
            port=self.pg_port,
            database=self.pg_database,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
