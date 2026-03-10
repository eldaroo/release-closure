"""
Configuration loader — reads config/settings.yaml and exposes typed settings.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings


def _load_yaml(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Settings file not found: {path}")
    with open(p) as fh:
        return yaml.safe_load(fh) or {}


class AgentConfig(BaseModel):
    name: str = "release-closure-agent"
    log_level: str = "INFO"
    state_db_path: str = "/data/rca/state.db"


class WebhookConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    secret: str


class GitHubConfig(BaseModel):
    token: str
    owner: str
    repo: str
    main_branch: str = "main"
    bot_email: str = "rca-bot@example.com"
    bot_name: str = "Release Closure Agent"


class ClaudeConfig(BaseModel):
    api_key: str
    model: str = "claude-opus-4-6"
    max_tokens: int = 8192
    temperature: float = 0.2


class NomadConfig(BaseModel):
    address: str = "http://127.0.0.1:4646"
    token: str = ""
    job_id: str
    namespace: str = "default"
    rollback_version_lookback: int = 3


class SmokeRoute(BaseModel):
    path: str
    expected_status: int = 200


class HealthConfig(BaseModel):
    production_url: str
    health_endpoint: str = "/health"
    smoke_test_routes: List[SmokeRoute] = Field(default_factory=list)
    timeout_seconds: int = 10
    verify_ssl: bool = True


class RetryConfig(BaseModel):
    max_retries_per_stage: int = 5
    max_identical_fingerprints: int = 2
    backoff_base_seconds: int = 30
    total_time_budget_minutes: int = 120


class EscalationConfig(BaseModel):
    slack_webhook_url: str = ""
    email_to: str = ""
    email_from: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    pagerduty_integration_key: str = ""


class TDDConfig(BaseModel):
    test_directory: str = "tests"
    test_file_prefix: str = "test_"
    always_write_test: bool = True


class GitConfig(BaseModel):
    fix_branch_prefix: str = "rca/fix"
    commit_message_prefix: str = "[RCA]"
    push_to_main: bool = True


class Settings(BaseModel):
    agent: AgentConfig
    webhook: WebhookConfig
    github: GitHubConfig
    claude: ClaudeConfig
    nomad: NomadConfig
    health: HealthConfig
    retry: RetryConfig
    escalation: EscalationConfig
    tdd: TDDConfig
    git: GitConfig

    @classmethod
    def from_file(cls, path: str = "config/settings.yaml") -> "Settings":
        raw = _load_yaml(path)
        return cls(**raw)


_settings: Optional[Settings] = None


def get_settings(path: str = "config/settings.yaml") -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_file(path)
    return _settings
