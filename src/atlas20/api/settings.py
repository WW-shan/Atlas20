"""Runtime settings for the Atlas20 API."""

from __future__ import annotations

import json
import os
from datetime import date
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


DEV_CORS_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]
DEV_LOCALHOST_HOSTS = {"localhost"}
DEFAULT_SECRET_KEY = "dev-only-do-not-use-in-prod"
# HMAC keys and API keys shorter than this are guessable offline; prod refuses them.
MIN_PROD_SECRET_LENGTH = 32


def _parse_string_collection(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            value = json.loads(stripped)
        else:
            return [item.strip() for item in stripped.split(",") if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise TypeError("expected comma-separated string or collection")


def _is_dev_origin(origin: str) -> bool:
    hostname = urlsplit(origin).hostname
    if hostname is None:
        return False
    if hostname.lower() in DEV_LOCALHOST_HOSTS:
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


class Settings(BaseSettings):
    env: Literal["dev", "test", "prod"] = "dev"
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: list(DEV_CORS_ORIGINS))
    cors_allow_credentials: bool = True
    db_url: str = "sqlite:///./data/atlas20.sqlite"
    # Secrets are SecretStr so repr(), model_dump() and logs never show them.
    secret_key: SecretStr = SecretStr(DEFAULT_SECRET_KEY)
    api_keys: Annotated[set[SecretStr], NoDecode] = Field(default_factory=set)
    jwt_auth_enabled: bool = False
    jwt_secret_key: SecretStr | None = None
    jwt_issuer: str | None = None
    jwt_audience: str | None = None
    jwt_leeway_seconds: int = Field(default=30, ge=0, le=300)
    enable_docs: bool = True
    serve_web_dist: bool = False
    web_dist_dir: Path = Path("apps/web/dist")
    peer_arb_url: str = "http://127.0.0.1:8787"
    report_root: Path = Path("reports")
    report_storage_warn_bytes: int = Field(default=0, ge=0)
    backup_root: Path = Path("backups")
    backup_retention_days: int = 30
    data_root: Path = Path("data")
    data_storage_warn_bytes: int = Field(default=0, ge=0)
    project_root: Path = Field(default_factory=lambda: Path(__file__).resolve().parents[3])
    anchor_date: date | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    log_file_path: Path | None = None
    sentry_dsn: str | None = None
    run_timeout_seconds: int = 1800
    worker_poll_interval_seconds: float = 2.0
    worker_heartbeat_interval_seconds: float = 2.0
    worker_cancel_grace_seconds: float = 3.0
    worker_metrics_port: int = 8001
    daily_refresh_enabled: bool = False
    daily_refresh_hour_utc: int = Field(default=2, ge=0, le=23)
    daily_refresh_minute_utc: int = Field(default=0, ge=0, le=59)
    # Grace period after the scheduled refresh time before the API reports
    # "missing". Two hours covers normal provider lag and worker queue time.
    daily_refresh_grace_minutes: int = Field(default=120, ge=0, le=1440)
    # Hours after the scheduled refresh at which a second, conditional attempt
    # fires. CMC publishes day D's close after 00:00 UTC on D+1 and is
    # sometimes still writing it when the first job runs; without a same-day
    # retry that miss costs a full day of stale ranks.
    daily_refresh_catchup_offset_hours: int = Field(default=4, ge=1, le=23)
    # The primary provider's latest completed date may lag today by this many
    # days before it is considered stale.
    # The primary feed should always carry yesterday. A lag of one day is
    # the normal state (today is still in progress); a lag of two means the
    # ranks being traded are a day old, which is exactly the failure this
    # whole check exists to catch.
    data_freshness_max_primary_lag_days: int = Field(default=1, ge=0, le=14)
    # Consecutive UTC calendar days with the same primary date before the feed
    # is considered stalled. Same-day catch-up retries do not double-count.
    data_freshness_max_no_advance_days: int = Field(default=2, ge=1, le=14)
    # CMC publishes rows asset-by-asset. A date only counts as the primary
    # feed's latest date once this fraction of cached assets covers it.
    data_freshness_min_primary_coverage: float = Field(default=0.9, ge=0.5, le=1.0)

    # hide_input_in_errors: a failing gate must not echo the raw settings
    # (secrets included) into the startup traceback.
    model_config = SettingsConfigDict(
        env_prefix="ATLAS20_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: Any) -> list[str]:
        return _parse_string_collection(value)

    @field_validator("api_keys", mode="before")
    @classmethod
    def parse_api_keys(cls, value: Any) -> set[str]:
        return set(_parse_string_collection(value))

    @model_validator(mode="after")
    def enforce_prod_gates(self) -> "Settings":
        if self.cors_allow_credentials and "*" in self.cors_origins:
            raise ValueError("ATLAS20_CORS_ORIGINS must not include '*' when credentials are allowed")
        if self.env == "prod":
            self.enable_docs = False
            if "*" in self.cors_origins:
                raise ValueError("ATLAS20_CORS_ORIGINS must not include '*' in prod")
            if not self.cors_origins or (
                self.cors_origins == DEV_CORS_ORIGINS and "ATLAS20_CORS_ORIGINS" not in os.environ
            ):
                raise ValueError("ATLAS20_CORS_ORIGINS must be set in prod")
            if any(_is_dev_origin(origin) for origin in self.cors_origins):
                raise ValueError("dev origins are not allowed in prod")
            secret_key = self.secret_key.get_secret_value()
            if not secret_key.strip() or secret_key == DEFAULT_SECRET_KEY:
                raise ValueError("ATLAS20_SECRET_KEY must be set to a real secret in prod")
            if self.jwt_auth_enabled and len(self.jwt_signing_key().strip()) < MIN_PROD_SECRET_LENGTH:
                raise ValueError(
                    "the JWT signing key (ATLAS20_JWT_SECRET_KEY, or ATLAS20_SECRET_KEY when that is unset) "
                    f"must be at least {MIN_PROD_SECRET_LENGTH} characters in prod"
                )
            if any(len(api_key.get_secret_value().strip()) < MIN_PROD_SECRET_LENGTH for api_key in self.api_keys):
                raise ValueError(f"ATLAS20_API_KEYS entries must be at least {MIN_PROD_SECRET_LENGTH} characters in prod")
            if not self.api_keys and not self.jwt_auth_enabled:
                raise ValueError("ATLAS20_API_KEYS or ATLAS20_JWT_AUTH_ENABLED must configure authentication in prod")
        return self

    def jwt_signing_key(self) -> str:
        """HS256 key for bearer tokens: ATLAS20_JWT_SECRET_KEY, else ATLAS20_SECRET_KEY."""
        if self.jwt_secret_key is not None and self.jwt_secret_key.get_secret_value():
            return self.jwt_secret_key.get_secret_value()
        return self.secret_key.get_secret_value()

    def resolved_web_dist_dir(self) -> Path:
        """Absolute path to compiled frontend SPA assets."""
        if self.web_dist_dir.is_absolute():
            return self.web_dist_dir
        return self.project_root / self.web_dist_dir


@lru_cache
def get_settings() -> Settings:
    return Settings()
