from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    environment: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"

    database_url: PostgresDsn
    db_pool_min_size: int = Field(default=2, ge=1)
    db_pool_max_size: int = Field(default=16, ge=1)
    db_command_timeout_seconds: float = Field(default=10.0, gt=0)
    db_statement_cache_size: int = Field(default=256, ge=0)

    jwt_secret: str = Field(min_length=32)
    jwt_algorithm: Literal["HS256", "HS512"] = "HS256"
    jwt_issuer: str = "starling"
    device_token_ttl_seconds: int = Field(default=3600, ge=300)
    operator_token_ttl_seconds: int = Field(default=900, ge=300)

    # Salt for device fingerprint hashing. Rotating it orphans every enrolled
    # device, so it must be treated as long-lived secret material.
    fingerprint_salt: str = Field(min_length=16)

    # Comma-separated 'id:base64key' entries; see app.crypto.TokenCipher.
    token_kek: str = ""
    token_kek_id: str = "v1"
    # When true the social gateway logs payloads instead of calling a platform.
    social_gateway_mock: bool = True
    publisher_enabled: bool = True

    # Meta app credentials. app_secret signs webhook payloads and exchanges
    # OAuth codes; it is the highest-value secret after the KEK.
    meta_app_id: str = ""
    meta_app_secret: str = ""
    # Echoed back on the webhook GET subscription handshake.
    meta_verify_token: str = ""
    meta_graph_version: str = "v21.0"
    oauth_redirect_uri: str = "http://localhost:8080/api/v1/oauth/meta/callback"
    oauth_state_ttl_seconds: int = Field(default=600, ge=60, le=3600)
    # Where to send the operator's browser once a page is attached.
    console_url: str = "http://localhost:5173"

    storage_backend: Literal["local", "s3"] = "local"
    local_storage_dir: str = "./var/media"
    public_base_url: str = "http://localhost:8080"
    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = "auto"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    media_upload_ttl_seconds: int = Field(default=900, ge=60, le=3600)

    default_poll_interval_seconds: int = Field(default=15, ge=5, le=300)
    max_log_batch_entries: int = Field(default=500, ge=1, le=5000)
    cors_allow_origins: list[str] = Field(default_factory=list)

    @field_validator("db_pool_max_size")
    @classmethod
    def _max_at_least_min(cls, v: int, info) -> int:
        min_size = info.data.get("db_pool_min_size", 1)
        if v < min_size:
            raise ValueError("db_pool_max_size must be >= db_pool_min_size")
        return v

    @field_validator("jwt_secret", "fingerprint_salt")
    @classmethod
    def _reject_placeholders(cls, v: str) -> str:
        if v.strip().lower() in {"changeme", "secret", "placeholder"}:
            raise ValueError("refusing to start with a placeholder secret")
        return v

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
