from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, model_validator


class Settings(BaseSettings):
    app_name: str = "Payments Control Panel"
    environment: str = "development"
    database_url: str = "postgresql+asyncpg://panel:panel@localhost:5432/panel"
    api_prefix: str = "/api/v1"
    cors_origins: str = "http://localhost:15173"
    enforce_auth: bool = False
    admin_token: str = ""
    operator_token: str = ""
    viewer_token: str = ""
    panel_admin_username: str = "admin"
    panel_admin_password_hash: str = ""
    panel_session_secret: str = ""
    panel_session_ttl_minutes: int = 720
    login_attempts_per_minute: int = Field(default=5, ge=1, le=60)
    login_global_attempts_per_minute: int = Field(default=60, ge=5, le=1000)
    lava_browser_channel: str | None = None
    lava_browser_headed: bool = False
    lava_qr_timeout_seconds: float = Field(default=20, gt=0, le=60)
    lava_browser_concurrency: int = Field(default=3, ge=1, le=10)
    smtp_enabled: bool = False
    smtp_host: str = "mailpit"
    smtp_port: int = 1025
    smtp_from: str = "support@panel.localhost"
    # Comma-separated local/owned domains. Never add public third-party domains.
    smtp_allowed_recipient_domains: str = "clients.localhost,gmail.localhost,yandex.localhost,outlook.localhost,mail.localhost,company.localhost"
    reconciliation_poll_seconds: int = 10
    run_reconciliation_worker: bool = True

    @model_validator(mode="after")
    def secure_production(self):
        if self.environment.lower() == "production":
            if not self.enforce_auth:
                raise ValueError("Production requires ENFORCE_AUTH=true")
            if len(self.panel_session_secret) < 32 or self.panel_session_secret.startswith("generate-"):
                raise ValueError("Production requires a random PANEL_SESSION_SECRET of at least 32 characters")
            if not self.panel_admin_password_hash.startswith("scrypt$") or "replace-with" in self.panel_admin_password_hash:
                raise ValueError("Production requires a configured panel password hash")
            for value in (self.admin_token, self.operator_token, self.viewer_token):
                if value and (len(value) < 32 or value.startswith(("generate-", "replace-"))):
                    raise ValueError("Production API tokens must be random strings of at least 32 characters")
        return self

    @property
    def smtp_recipient_domain_set(self) -> set[str]:
        return {item.strip().lower() for item in self.smtp_allowed_recipient_domains.split(",") if item.strip()}

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
