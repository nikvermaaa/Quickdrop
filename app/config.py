import os
try:
    from pydantic import BaseModel
except ImportError:
    class BaseModel:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

def _load_env_file():
    candidates = [
        os.path.join(os.path.dirname(__file__), ".env"),
        os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"),
        "/app/.env",
        ".env",
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            k, v = k.strip(), v.strip()
                            if k:
                                os.environ.setdefault(k, v)
                break
            except Exception:
                pass

_load_env_file()


def _positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


class Settings(BaseModel):
    PORT: int = int(os.getenv("PORT", "8000"))
    DATABASE_URL: str = os.getenv("DATABASE_URL", "postgresql+asyncpg://quickdrop:quickdrop@postgres:5432/quickdrop_db")
    PAYSWIFT_API_TOKEN: str = os.getenv("PAYSWIFT_API_TOKEN", "")
    PAYSWIFT_BASE_URL: str = os.getenv("PAYSWIFT_BASE_URL", "")
    
    DEMO_MODE: bool = os.getenv("QUICKDROP_DEMO_MODE", "").lower() in ("1", "true")
    ENABLE_TEST_RESET: bool = os.getenv("QUICKDROP_ENABLE_TEST_RESET", "").lower() in ("1", "true")
    OPS_USERNAME: str = os.getenv("QUICKDROP_OPS_USERNAME", "ops")
    OPS_PASSWORD: str = os.getenv("QUICKDROP_OPS_PASSWORD", "")
    GATEWAY_TOKEN: str = os.getenv("QUICKDROP_GATEWAY_TOKEN", "")
    OPS_ORIGIN: str = os.getenv("QUICKDROP_OPS_ORIGIN", "").rstrip("/")

    # LLM Settings
    LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "offline").lower()
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "")
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
    GROQ_MODEL: str = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant")

    # Telegram Bot Settings
    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_SESSION_TIMEOUT_SECONDS: int = int(os.getenv("TELEGRAM_SESSION_TIMEOUT_SECONDS", "240"))
    TELEGRAM_REFERENCE_DATE: str = os.getenv("TELEGRAM_REFERENCE_DATE", "")

    OPS_MONITOR_INTERVAL_SECONDS: int = _positive_int("QUICKDROP_OPS_MONITOR_INTERVAL_SECONDS", 60)
    OPS_PAYOUT_ALERT_AGE_SECONDS: int = _positive_int("QUICKDROP_OPS_PAYOUT_ALERT_AGE_SECONDS", 900)
    OPS_QUEUE_ALERT_COUNT: int = _positive_int("QUICKDROP_OPS_QUEUE_ALERT_COUNT", 25)
    OPS_TELEGRAM_ALERT_FAILURES: int = _positive_int("QUICKDROP_OPS_TELEGRAM_ALERT_FAILURES", 3)
    OPS_TELEGRAM_ALERT_STALE_SECONDS: int = _positive_int("QUICKDROP_OPS_TELEGRAM_ALERT_STALE_SECONDS", 120)

settings = Settings()
