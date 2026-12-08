from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"  # dev | staging | prod
    database_url: str = "postgresql://growbiz_app:change-me@localhost:5432/growbiz"
    jwt_secret: str = Field(min_length=32)
    jwt_issuer: str = "growbiz"
    access_token_minutes: int = 15
    refresh_token_days: int = 30
    invitation_days: int = 7
    max_failed_logins: int = 5
    lockout_minutes: int = 15
    cors_origins: list[str] = ["http://localhost:3000"]
    llm_providers_file: str = "app/llm/providers.yaml"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
