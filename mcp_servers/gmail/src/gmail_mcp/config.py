"""Server settings, read from environment variables (prefix ``GMAIL_MCP_``) or a ``.env`` file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# gmail.modify covers read, label changes and send; nothing here can permanently delete mail.
DEFAULT_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GMAIL_MCP_", env_file=".env", extra="ignore")

    # OAuth
    credentials_file: Path = Path("credentials/credentials.json")
    token_file: Path = Path("credentials/token.json")
    scopes: Annotated[list[str], NoDecode] = Field(default_factory=lambda: list(DEFAULT_SCOPES))

    # Sending guard rails. The LLM reads untrusted email content, so a prompt-injected email could
    # try to make the agent mail data elsewhere. Sending only goes to allowlisted recipients.
    enable_send: bool = True
    allowed_recipients: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Limits
    max_body_chars: int = Field(default=20_000, ge=500)
    max_search_results: int = Field(default=100, ge=1, le=500)

    # Retries for transient Gmail API failures (429, 5xx, network errors)
    retry_attempts: int = Field(default=4, ge=1, le=10)
    retry_base_delay: float = Field(default=1.0, ge=0)
    retry_max_delay: float = Field(default=30.0, ge=0)

    # Runtime
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    transport: Literal["stdio", "streamable-http"] = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765

    @field_validator("scopes", "allowed_recipients", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("allowed_recipients")
    @classmethod
    def _lowercase(cls, value: list[str]) -> list[str]:
        return [item.lower() for item in value]


@lru_cache
def get_settings() -> Settings:
    return Settings()
