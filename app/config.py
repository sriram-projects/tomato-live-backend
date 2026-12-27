"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_name: str = "Tomato Live API"
    app_version: str = "0.1.0"
    database_url: str = os.getenv("DATABASE_URL", "").strip()
    redis_url: str = os.getenv("REDIS_URL", "").strip()
    jwt_secret: str = os.getenv("JWT_SECRET", "tomato-live-dev-secret-change-me")
    jwt_algorithm: str = os.getenv("JWT_ALGORITHM", "HS256")
    jwt_expire_minutes: int = int(os.getenv("JWT_EXPIRE_MINUTES", "1440"))
    enable_eval_hooks: bool = _as_bool(os.getenv("ENABLE_EVAL_HOOKS"), default=False)
    # Phase 2: Location, Dispatch & Tracking settings
    rider_offline_seconds: int = int(os.getenv("RIDER_OFFLINE_SECONDS", "60"))
    offer_ttl_seconds: int = int(os.getenv("OFFER_TTL_SECONDS", "30"))
    dispatch_radius_km: float = float(os.getenv("DISPATCH_RADIUS_KM", "20.0"))
    avg_rider_speed_kmh: float = float(os.getenv("AVG_RIDER_SPEED_KMH", "25.0"))
    # Phase 3: Payment Webhook & AI Support settings
    payment_webhook_secret: str = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
    payment_webhook_tolerance_seconds: int = int(
        os.getenv("PAYMENT_WEBHOOK_TOLERANCE_SECONDS", "0")
    )
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "").strip()
    openai_model: str = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()

    @property
    def effective_database_url(self) -> str:
        """Return configured PostgreSQL URL or fallback to local SQLite."""
        if not self.database_url:
            return "sqlite:///./tomato_live.db"
        # Normalize common Heroku/Render postgres:// URLs for SQLAlchemy 2 + psycopg3
        if self.database_url.startswith("postgres://"):
            return self.database_url.replace("postgres://", "postgresql+psycopg://", 1)
        if self.database_url.startswith("postgresql://"):
            return self.database_url.replace("postgresql://", "postgresql+psycopg://", 1)
        return self.database_url


def is_eval_hooks_enabled() -> bool:
    """Dynamically check ENABLE_EVAL_HOOKS so runtime env overrides work cleanly."""
    return _as_bool(os.getenv("ENABLE_EVAL_HOOKS"), default=settings.enable_eval_hooks)


settings = Settings()
