from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    APP_NAME: str = "GroceryManagement API"
    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"

    DATABASE_URL: str = "sqlite+aiosqlite:///./dev.db"
    DATABASE_MIGRATION_URL: str | None = None

    CLERK_ISSUER: str = ""
    CLERK_JWKS_URL: str = ""
    CLERK_AUTHORIZED_PARTIES: Annotated[list[str], NoDecode] = []
    CLERK_SECRET_KEY: str | None = None
    CORS_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = [
        "http://localhost:8081",
        "http://localhost:19006",
        "http://localhost:3000",
    ]

    JWKS_CACHE_TTL_SECONDS: int = 3600
    JWKS_REFRESH_COOLDOWN_SECONDS: int = 30
    JWT_LEEWAY_SECONDS: int = 10

    HF_TOKEN: str = ""
    HF_MODEL_ID: str = "Qwen/Qwen2.5-72B-Instruct"
    HF_TIMEOUT_SECONDS: float = 20.0
    DAILY_MEAL_SCHEDULER_ENABLED: bool = True
    DAILY_MEAL_SCHEDULER_POLL_SECONDS: int = 60
    DAILY_MEAL_STALE_GENERATING_SECONDS: int = 600
    DAILY_MEAL_LEASE_SECONDS: int = 120
    DAILY_MEAL_HEARTBEAT_SECONDS: int = 30

    # Public read-only product demo mode (disabled by default; never weakens Clerk auth)
    PUBLIC_DEMO_ENABLED: bool = False
    DEMO_HOUSEHOLD_ID: str = ""
    DEMO_RATE_LIMIT_REQUESTS: int = 120
    DEMO_RATE_LIMIT_WINDOW_SECONDS: int = 60
    DEMO_CACHE_MAX_AGE_SECONDS: int = 60

    # Isolated Experimental V10.6 OCR Service (disabled by default; never replaces production OCR)
    EXPERIMENTAL_OCR_ENABLED: bool = False
    EXPERIMENTAL_OCR_PRIMARY: bool = False
    EXISTING_OCR_FALLBACK_ENABLED: bool = True
    EXPERIMENTAL_OCR_PROVIDER: str = "qwen3_vl_30b_v10_6"
    EXPERIMENTAL_OCR_MODEL: str = "Qwen/Qwen3-VL-30B-A3B-Instruct"
    EXPERIMENTAL_OCR_BASE_URL: str = "https://router.huggingface.co/v1/chat/completions"
    EXPERIMENTAL_OCR_API_KEY: str = ""
    EXPERIMENTAL_OCR_TIMEOUT_SECONDS: float = 90.0

    # External RapidOCR microservice configuration (Phase A integration)
    OCR_PROVIDER: Literal[
        "auto", "remote_rapidocr", "rapidocr", "local_vision", "tesseract"
    ] = "auto"
    OCR_REMOTE_BASE_URL: str = ""
    OCR_API_TOKEN: str = ""
    OCR_REMOTE_CONNECT_TIMEOUT_SECONDS: float = Field(default=8.0, gt=0.0, le=60.0)
    OCR_REMOTE_READ_TIMEOUT_SECONDS: float = Field(default=25.0, gt=0.0, le=300.0)
    OCR_REMOTE_MAX_RETRIES: int = Field(default=1, ge=0, le=5)
    OCR_REMOTE_FALLBACK_TO_TESSERACT: bool = False

    # Opt-in Global OCR Research Dataset contribution (disabled by default; backend-only secret)
    HF_RESEARCH_UPLOAD_ENABLED: bool = False
    HF_RESEARCH_DATASET_REPO: str = ""
    HF_RESEARCH_WRITE_TOKEN: str = ""
    RESEARCH_CONSENT_SALT: str = ""
    RESEARCH_OUTBOX_WORKER_ENABLED: bool = False
    RESEARCH_OUTBOX_POLL_SECONDS: int = 120
    RESEARCH_OUTBOX_BATCH_SIZE: int = 20
    RESEARCH_OUTBOX_LEASE_SECONDS: int = 300
    # Phase 3.6/3.7: Receipt image staging & research upload (ALL disabled by default)
    RESEARCH_IMAGE_CONTRIBUTION_ENABLED: bool = False
    RESEARCH_IMAGE_STAGING_BACKEND: str = "local"  # "local" (dev/test) | "s3" (private bucket)
    RESEARCH_IMAGE_STAGING_DIR: str = "/tmp/grocery_research_image_staging"
    RESEARCH_IMAGE_RETENTION_HOURS: int = 24
    # Private S3-compatible object storage (Cloudflare R2 / AWS S3 / Backblaze B2) — backend-only
    RESEARCH_S3_ENDPOINT_URL: str = ""
    RESEARCH_S3_BUCKET: str = ""
    RESEARCH_S3_REGION: str = "auto"
    RESEARCH_S3_ACCESS_KEY_ID: str = ""
    RESEARCH_S3_SECRET_ACCESS_KEY: str = ""
    RESEARCH_S3_KMS_KEY_ID: str = ""

    @field_validator("CLERK_AUTHORIZED_PARTIES", "CORS_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _parse_authorized_parties(cls, value: object) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("CLERK_AUTHORIZED_PARTIES must be a list or comma-separated string")

    @model_validator(mode="after")
    def _validate_production_database(self) -> "Settings":
        """Refuse to run in production with a missing or SQLite DATABASE_URL.

        SQLite is fine for local development and Docker Compose, but must never be
        used in production (Render), where data would be lost on every restart.
        """
        if self.ENVIRONMENT == "production":
            url = (self.DATABASE_URL or "").strip()
            if not url or url.startswith("sqlite"):
                raise ValueError(
                    "DATABASE_URL must be set to a non-SQLite URL (e.g. pooled Neon "
                    "PostgreSQL) when ENVIRONMENT=production. SQLite is not supported "
                    "in production."
                )
        return self

    @property
    def effective_jwks_url(self) -> str:
        if self.CLERK_JWKS_URL:
            return self.CLERK_JWKS_URL
        if self.CLERK_ISSUER:
            return f"{self.CLERK_ISSUER.rstrip('/')}/.well-known/jwks.json"
        return ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
