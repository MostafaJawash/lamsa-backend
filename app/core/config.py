import os
from functools import lru_cache
from ipaddress import ip_network
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote_plus

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MIN_JWT_SECRET_BYTES = 32
MIN_OTP_TOKEN_CHARS = 16

CommaList = Annotated[list[str], NoDecode]

# The dotenv file Settings reads (default .env). LAMSA_ENV_FILE="" disables it: the test suite
# sets that before importing the app, so it never reads a developer's .env.
ENV_FILE: str | None = os.environ.get("LAMSA_ENV_FILE", ".env") or None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "Lamsa API"
    APP_ENV: str = "development"
    DEBUG: bool = False

    DB_HOST: str = "localhost"
    DB_PORT: int = 3306
    DB_NAME: str
    DB_USER: str
    DB_PASSWORD: str
    TEST_DATABASE_NAME: str = "lamsa_test"

    STORAGE_BACKEND: str = "local"
    MEDIA_ROOT: Path = Path("./media")
    MEDIA_URL: str = "http://127.0.0.1:8000/media"
    MAX_UPLOAD_MB: int = 5

    JWT_SECRET: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_MINUTES: int = 15
    REFRESH_TOKEN_DAYS: int = 60
    REFRESH_REUSE_GRACE_SECONDS: int = 20
    SIGNUP_TOKEN_MINUTES: int = 10

    GOOGLE_CLIENT_IDS: CommaList = []
    GOOGLE_DEV_MODE: bool = False

    DEFAULT_PHONE_REGION: str = "SY"
    CORS_ORIGINS: CommaList = ["http://localhost:3000", "http://127.0.0.1:3000"]
    # Peers (IPs or CIDRs) whose X-Forwarded-For is read for the client IP: our Nginx and the
    # website server only. Empty: trust nobody, use the socket address (see README).
    TRUSTED_PROXY_IPS: CommaList = []
    # Deprecated (one release): with TRUSTED_PROXY_IPS empty, true keeps the old behaviour (the
    # first X-Forwarded-For entry from any peer) and logs a warning at startup.
    TRUST_PROXY_HEADERS: bool = False

    PUSH_BACKEND: str = "log"  # log | firebase
    FIREBASE_CREDENTIALS_PATH: Path | None = None
    RUN_WORKER_IN_APP: bool | None = None  # default: true only when APP_ENV=development

    # Cache (Valkey, redis protocol). Optional at runtime: when it is down, requests bypass it.
    CACHE_ENABLED: bool = True
    CACHE_URL: str = "redis://127.0.0.1:6379/0"
    CACHE_KEY_PREFIX: str = "lamsa:"
    # Connect/read timeout per cache call. Not lower: on a busy asyncio worker the measured time
    # includes event-loop lag, and a tight timeout would switch a healthy cache off exactly under
    # load (measured in the load test). A dead server still fails at once (connection refused).
    CACHE_TIMEOUT_MS: int = 1000

    # Realtime (WebSocket) order updates. Tickets and the pub/sub channel live in the cache
    # server (Valkey) so every API worker sees them; CACHE_ENABLED=false uses an in-process
    # backend (single process only).
    REALTIME_ENABLED: bool = True
    REALTIME_TICKET_TTL_SECONDS: int = Field(default=30, ge=5, le=300)
    REALTIME_TICKETS_PER_MINUTE: int = Field(default=20, ge=1)  # per user
    REALTIME_MAX_CONNECTION_SECONDS: int = Field(default=900, ge=30)  # = ACCESS_TOKEN_MINUTES
    REALTIME_MAX_CONNECTIONS_PER_USER: int = Field(default=5, ge=1)
    REALTIME_PING_SECONDS: int = Field(default=25, ge=1)
    REALTIME_QUEUE_SIZE: int = Field(default=100, ge=1)  # per connection; overflow closes it (1013)
    REALTIME_PUBLISH_TIMEOUT_MS: int = Field(default=1000, ge=50)

    # Password hashing under load: at most this many hash/verify operations at once per process.
    PASSWORD_HASH_CONCURRENCY: int = Field(default_factory=lambda: os.cpu_count() or 2, ge=1)
    PASSWORD_HASH_QUEUE_TIMEOUT: float = 5.0  # seconds waiting for a slot before 503 SERVICE_BUSY

    # Database pool. Keep workers x (DB_POOL_SIZE + DB_MAX_OVERFLOW) + worker process below
    # MySQL max_connections (see README).
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: float = 5.0  # seconds waiting for a connection before 503 SERVICE_BUSY
    DB_POOL_RECYCLE: int = 3600

    # Observability
    SLOW_QUERY_MS: int = 200
    SLOW_REQUEST_MS: int = 1000
    LOG_LEVEL: str = "INFO"  # DEBUG | INFO | WARNING | ERROR | CRITICAL
    LOG_FORMAT: str = "json"  # json (one object per line) | text (readable, for local development)

    # Telegram (optional, like the cache): one forum-mode group with two topics. Without a token
    # and chat id the feature does nothing. A missing topic id sends to the group's General topic.
    TELEGRAM_BOT_TOKEN: str | None = None
    TELEGRAM_CHAT_ID: str | None = None
    TELEGRAM_TOPIC_ID_ORDERS: int | None = None
    TELEGRAM_TOPIC_ID_ALERTS: int | None = None
    TELEGRAM_TIMEOUT_SECONDS: float = Field(default=3.0, gt=0)

    # Phone verification (OTP). Always required for a new account and for a phone change; there is
    # no switch to turn it off. The channel is swappable: log (development, tests) | whatsapp (the
    # Node sidecar in sidecar/whatsapp). A future SMS provider is one more backend value.
    OTP_BACKEND: str = "log"
    OTP_CODE_LENGTH: int = Field(default=6, ge=4, le=8)
    OTP_TTL_SECONDS: int = Field(default=300, ge=30)  # life of a code
    OTP_MAX_ATTEMPTS: int = Field(default=5, ge=1)  # wrong guesses before a code is dead
    OTP_RESEND_COOLDOWN_SECONDS: int = Field(default=60, ge=0)  # per phone, between two sends
    OTP_MAX_SENDS_PER_PHONE_PER_HOUR: int = Field(default=5, ge=1)
    OTP_MAX_SENDS_PER_PHONE_PER_DAY: int = Field(default=10, ge=1)
    # Mobile networks often share one IP (CGNAT), so this is deliberately looser than the phone limit.
    OTP_MAX_SENDS_PER_IP_PER_HOUR: int = Field(default=20, ge=1)
    # Hard cap over everything: protects the sending WhatsApp number from a flood of requests.
    OTP_GLOBAL_MAX_SENDS_PER_HOUR: int = Field(default=100, ge=1)
    # Wrong guesses over all codes of one phone, so asking for a new code does not reset the budget.
    OTP_MAX_FAILED_VERIFICATIONS_PER_PHONE_PER_HOUR: int = Field(default=10, ge=1)
    OTP_VERIFIED_TOKEN_MINUTES: int = Field(default=10, ge=1)
    OTP_WHATSAPP_URL: str = "http://127.0.0.1:3100"
    OTP_WHATSAPP_TOKEN: str | None = None  # shared secret with the sidecar
    OTP_WHATSAPP_TIMEOUT_SECONDS: float = Field(default=8.0, gt=0)

    @field_validator("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_TOPIC_ID_ORDERS", "TELEGRAM_TOPIC_ID_ALERTS", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _log_level(cls, value: Any) -> Any:
        level = str(value).strip().upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        return level

    @field_validator("LOG_FORMAT")
    @classmethod
    def _log_format(cls, value: str) -> str:
        if value not in ("json", "text"):
            raise ValueError("LOG_FORMAT must be 'json' or 'text'")
        return value

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_CHAT_ID)

    @field_validator("GOOGLE_CLIENT_IDS", "CORS_ORIGINS", "TRUSTED_PROXY_IPS", mode="before")
    @classmethod
    def _split_commas(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("TRUSTED_PROXY_IPS")
    @classmethod
    def _valid_proxy_networks(cls, value: list[str]) -> list[str]:
        for item in value:
            try:
                ip_network(item, strict=False)
            except ValueError:
                raise ValueError(f"TRUSTED_PROXY_IPS: {item!r} is not an IP address or CIDR") from None
        return value

    @field_validator("JWT_SECRET")
    @classmethod
    def _secret_long_enough(cls, value: str) -> str:
        if len(value.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
            raise ValueError(
                f"JWT_SECRET must be at least {MIN_JWT_SECRET_BYTES} bytes; generate one with "
                'python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return value

    @model_validator(mode="after")
    def _google_dev_mode_only_in_development(self) -> "Settings":
        if self.GOOGLE_DEV_MODE and self.APP_ENV != "development":
            raise ValueError("GOOGLE_DEV_MODE=true is only allowed when APP_ENV=development")
        return self

    @model_validator(mode="after")
    def _push_backend(self) -> "Settings":
        if self.PUSH_BACKEND not in ("log", "firebase"):
            raise ValueError("PUSH_BACKEND must be 'log' or 'firebase'")
        if self.PUSH_BACKEND == "firebase":
            path = self.FIREBASE_CREDENTIALS_PATH
            if path is None or not path.is_file() or not os.access(path, os.R_OK):
                raise ValueError("PUSH_BACKEND=firebase needs a readable FIREBASE_CREDENTIALS_PATH (service account JSON)")
        return self

    @field_validator("OTP_WHATSAPP_TOKEN", mode="before")
    @classmethod
    def _otp_token_blank_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _otp_backend(self) -> "Settings":
        if self.OTP_BACKEND not in ("log", "whatsapp"):
            raise ValueError("OTP_BACKEND must be 'log' or 'whatsapp'")
        if self.OTP_BACKEND == "log" and self.APP_ENV == "production":
            raise ValueError("OTP_BACKEND=log only logs the codes; it is not allowed when APP_ENV=production")
        if self.OTP_BACKEND == "whatsapp":
            if not self.OTP_WHATSAPP_TOKEN or len(self.OTP_WHATSAPP_TOKEN) < MIN_OTP_TOKEN_CHARS:
                raise ValueError(f"OTP_BACKEND=whatsapp needs OTP_WHATSAPP_TOKEN (at least {MIN_OTP_TOKEN_CHARS} characters)")
            if not self.OTP_WHATSAPP_URL.startswith(("http://", "https://")):
                raise ValueError("OTP_WHATSAPP_URL must start with http:// or https://")
        return self

    @property
    def run_worker_in_app(self) -> bool:
        return self.RUN_WORKER_IN_APP if self.RUN_WORKER_IN_APP is not None else self.APP_ENV == "development"

    @property
    def DATABASE_URL(self) -> str:
        return (
            f"mysql+aiomysql://{self.DB_USER}:{quote_plus(self.DB_PASSWORD)}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}?charset=utf8mb4"
        )

    @property
    def MAX_UPLOAD_BYTES(self) -> int:
        return self.MAX_UPLOAD_MB * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
