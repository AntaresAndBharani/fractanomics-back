from __future__ import annotations

import json
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _parse_str_list(value: str | list[str]) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    raw = value.strip()
    if not raw:
        return []
    if raw.startswith("["):
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in raw.split(",") if part.strip()]


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "local"
    cors_origins: Annotated[list[str], NoDecode] = ["*"]
    http_timeout_seconds: float = 8.0
    quote_ttl_seconds: int = 60
    quote_concurrency: int = 12
    stale_max_age_seconds: int = 86400
    yahoo_base_urls: Annotated[list[str], NoDecode] = [
        "https://query1.finance.yahoo.com",
        "https://query2.finance.yahoo.com",
    ]
    binance_base_url: str = ""
    binance_base_urls: Annotated[list[str], NoDecode] = [
        "https://api.binance.com",
        "https://data-api.binance.vision",
    ]
    history_gcs_bucket: str = ""
    history_gcs_prefix: str = "local"
    history_local_dir: str = ""
    ondemand_gcs_prefix: str = ""
    ondemand_history_ttl_seconds: int = 86400
    ondemand_http_timeout_seconds: float = 15.0
    portfolio_gcs_bucket: str = ""
    portfolio_gcs_prefix: str = ""
    portfolio_local_dir: str = ""
    portfolio_max_bytes: int = 262_144
    auth_gcs_bucket: str = ""
    auth_gcs_prefix: str = ""
    auth_local_dir: str = ""
    ibkr_gcs_bucket: str = ""
    ibkr_gcs_prefix: str = ""
    ibkr_local_dir: str = ""
    ibkr_encryption_key: str = ""
    ibkr_flex_base_url: str = (
        "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
    )
    ibkr_max_upload_bytes: int = 10_485_760
    ibkr_sync_cooldown_seconds: int = 60
    ibkr_http_timeout_seconds: float = 20.0
    ibkr_poll_max_attempts: int = 8
    ibkr_poll_base_delay_seconds: float = 2.0
    auth_cookie_secure: bool | None = None
    auth_cookie_name: str = ""
    auth_session_ttl_seconds: int = 86_400
    auth_remember_ttl_seconds: int = 2_592_000
    auth_max_failed_attempts: int = 5
    auth_lockout_seconds: int = 900
    auth_ip_rate_limit_max: int = 30
    auth_ip_rate_limit_window_seconds: int = 300
    app_public_base_url: str = ""
    gcs_access_token: str = ""
    history_cache_ttl_seconds: int = 600
    history_stale_after_seconds: int = 129600
    daily_cache_max_entries: int = 160
    derived_cache_max_entries: int = 320
    quote_cache_max_entries: int = 2048
    search_cache_ttl_seconds: int = 300
    bundle_build_concurrency: int = 24
    bundle_part_size: int = 75
    bundle_sync_window_end_hour_utc: int = 2
    bundle_sync_window_ttl_seconds: int = 1800
    bundle_refresh_cooldown_seconds: int = 60
    horizon_concurrency: int = 24
    horizon_cache_max_entries: int = 128
    recent_entries_concurrency: int = 32
    recent_entries_cache_max_entries: int = 16
    recent_entries_refresh_cooldown_seconds: int = 60
    recent_entries_latest_ram_ttl_seconds: int = 300
    recent_entries_max_snapshot_age_days: int = 7
    sync_http_timeout_seconds: float = 30.0
    sync_concurrency: int = 6
    sync_request_delay_seconds: float = 0.0
    sync_max_retries: int = 2
    sync_retry_base_delay_seconds: float = 1.0
    log_level: str = "INFO"

    @field_validator("cors_origins", "yahoo_base_urls", "binance_base_urls", mode="before")
    @classmethod
    def _validate_list_field(cls, value: str | list[str]) -> list[str]:
        return _parse_str_list(value)

    @property
    def effective_binance_base_urls(self) -> list[str]:
        single = self.binance_base_url.strip()
        if single:
            return [single]
        return self.binance_base_urls or [
            "https://api.binance.com",
            "https://data-api.binance.vision",
        ]

    @property
    def effective_ondemand_gcs_prefix(self) -> str:
        return self.ondemand_gcs_prefix.strip() or self.history_gcs_prefix.strip()

    @property
    def effective_portfolio_gcs_bucket(self) -> str:
        return self.portfolio_gcs_bucket.strip() or self.history_gcs_bucket.strip()

    @property
    def effective_portfolio_gcs_prefix(self) -> str:
        return self.portfolio_gcs_prefix.strip() or self.history_gcs_prefix.strip()

    @property
    def effective_portfolio_local_dir(self) -> str:
        return self.portfolio_local_dir.strip() or self.history_local_dir.strip()

    @property
    def effective_auth_gcs_prefix(self) -> str:
        return self.auth_gcs_prefix.strip() or self.history_gcs_prefix.strip()

    @property
    def effective_ibkr_gcs_bucket(self) -> str:
        """Keep private IBKR credentials/snapshots strictly isolated to AUTH_GCS_BUCKET."""
        return self.ibkr_gcs_bucket.strip() or self.auth_gcs_bucket.strip()

    @property
    def effective_ibkr_gcs_prefix(self) -> str:
        return self.ibkr_gcs_prefix.strip() or self.effective_auth_gcs_prefix

    @property
    def effective_ibkr_local_dir(self) -> str:
        return self.ibkr_local_dir.strip() or self.auth_local_dir.strip()

    @property
    def effective_auth_cookie_secure(self) -> bool:
        if self.auth_cookie_secure is not None:
            return self.auth_cookie_secure
        return self.app_env.strip().lower() not in {"local", "test"}

    @property
    def effective_auth_cookie_name(self) -> str:
        custom = self.auth_cookie_name.strip()
        if custom:
            return custom
        if self.effective_auth_cookie_secure:
            return "__Host-fractanomics_session"
        return "fractanomics_session"

    @property
    def effective_app_public_base_url(self) -> str:
        return self.app_public_base_url.strip().rstrip("/")
