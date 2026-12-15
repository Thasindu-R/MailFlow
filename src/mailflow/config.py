"""MailFlow configuration, loaded from a YAML file (default: config/mailflow.yaml)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config" / "mailflow.yaml"


class FilterRule(BaseModel):
    """One monitoring condition. An email is processed if it satisfies at least one rule."""

    name: str
    senders: list[str] = Field(default_factory=list, description="Addresses, domains or name fragments")
    subject_keywords: list[str] = Field(default_factory=list)
    match_mode: Literal["any", "all"] = "any"
    unread_only: bool = False
    labels: list[str] = Field(default_factory=list)
    extra_query: str | None = None
    priority_hint: Literal["critical", "high", "medium", "low"] | None = Field(
        None, description="Minimum priority for emails matched by this rule"
    )
    enabled: bool = True

    @model_validator(mode="after")
    def _has_condition(self) -> FilterRule:
        if not (self.senders or self.subject_keywords or self.extra_query):
            raise ValueError(f"rule {self.name!r} needs senders, subject_keywords or extra_query")
        if self.match_mode == "all" and not (self.senders and self.subject_keywords):
            raise ValueError(f"rule {self.name!r}: match_mode 'all' needs both senders and subject_keywords")
        return self


DEFAULT_MODELS = {"anthropic": "claude-opus-5-5", "groq": "openai/gpt-oss-120b"}


class LLMConfig(BaseModel):
    provider: Literal["anthropic", "groq"] = "anthropic"
    model: str | None = Field(None, description="Defaults to the provider's recommended model")
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_tokens: int = Field(16_000, ge=1024)
    max_body_chars: int = Field(60_000, ge=1000, description="Email text sent to the model")
    refusal_fallback: bool = Field(True, description="Anthropic only")
    timeout_seconds: float = 300
    max_retries: int = Field(4, ge=0, le=10)

    @property
    def model_id(self) -> str:
        return self.model or DEFAULT_MODELS[self.provider]


class GmailServerConfig(BaseModel):
    command: str | None = Field(None, description="Path to gmail-mcp executable")
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    call_timeout_seconds: float = 120

    def resolved_command(self) -> str:
        if self.command:
            return self.command
        exe = "gmail-mcp.exe" if sys.platform == "win32" else "gmail-mcp"
        sub = "Scripts" if sys.platform == "win32" else "bin"
        return str(ROOT / "mcp_servers" / "gmail" / ".venv" / sub / exe)

    def resolved_cwd(self) -> str:
        return self.cwd or str(ROOT / "mcp_servers" / "gmail")


class AppConfig(BaseModel):
    destination_email: str
    delivery_mode: Literal["per_email", "digest"] = "per_email"
    rules: list[FilterRule]

    poll_interval_seconds: int = Field(300, ge=30)
    lookback: str = Field("7d", pattern=r"^\d+[dmy]$", description="Only consider mail newer than this")
    max_emails_per_run: int = Field(20, ge=1, le=200)
    max_attempts: int = Field(3, ge=1, le=20, description="Attempts per email before giving up")

    processed_label: str = "MailFlow/Processed"
    mark_as_read: bool = False
    ignore_own_messages: bool = Field(True, description="Skip mail sent by the monitored account itself")
    subject_prefix: str = "[MailFlow]"

    database_path: Path = ROOT / "data" / "mailflow.db"
    log_dir: Path = ROOT / "logs"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    llm: LLMConfig = Field(default_factory=LLMConfig)
    gmail_server: GmailServerConfig = Field(default_factory=GmailServerConfig)

    @field_validator("destination_email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip()
        if "@" not in v or " " in v:
            raise ValueError("destination_email must be an email address")
        return v

    @field_validator("rules")
    @classmethod
    def _rules(cls, v: list[FilterRule]) -> list[FilterRule]:
        if not any(r.enabled for r in v):
            raise ValueError("at least one enabled rule is required")
        names = [r.name for r in v]
        if len(names) != len(set(names)):
            raise ValueError("rule names must be unique")
        return v

    @field_validator("database_path", "log_dir")
    @classmethod
    def _relative_to_root(cls, v: Path) -> Path:
        return v if v.is_absolute() else ROOT / v

    @property
    def active_rules(self) -> list[FilterRule]:
        return [r for r in self.rules if r.enabled]


def load_config(path: str | Path | None = None) -> AppConfig:
    path = Path(path or os.environ.get("MAILFLOW_CONFIG") or DEFAULT_CONFIG)
    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}. Copy config/mailflow.example.yaml to config/mailflow.yaml."
        )
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(data)
