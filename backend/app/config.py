import os
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List

_ENV_FILE_PATH = Path(__file__).resolve().parent.parent / ".env"
# Absolute path to project root for ChromaDB fallback
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

class Settings(BaseSettings):
    # Supabase
    SUPABASE_URL: str
    SUPABASE_ANON_KEY: str
    SUPABASE_SERVICE_ROLE_KEY: str
    SUPABASE_JWT_SECRET: str
    
    # Gemini
    GEMINI_API_KEY: str
    GEMINI_MODEL: str = "gemini-flash-lite-latest"
    
    # ChromaDB
    CHROMA_HOST: str = "localhost"
    CHROMA_PORT: int = 8001
    CHROMA_DATA_PATH: str = str(PROJECT_ROOT / "chroma_data")
    
    # RAG Configuration
    CHUNK_SIZE: int = 500
    CHUNK_OVERLAP: int = 50
    TOP_K_RESULTS: int = 8
    DEFAULT_TEMPERATURE: float = 0.3
    DEFAULT_MAX_TOKENS: int = 4096
    
    # App
    ENVIRONMENT: str = "development"
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173,http://127.0.0.1:5173,http://127.0.0.1:3000"
    MAX_UPLOAD_SIZE_MB: int = 50

    # Answer cache
    CACHE_ENABLED: bool = True
    CACHE_TTL_HOURS: float = 24.0

    # Weekly digest metrics & thresholds
    MINUTES_SAVED_PER_QUERY: float = 5.0
    DIGEST_MIN_FAITHFULNESS: float = 0.70
    DIGEST_MIN_PRECISION_AT_K: float = 0.50
    DIGEST_MAX_ERROR_RATE: float = 0.05
    DIGEST_MIN_CITATION_RATE: float = 0.80
    DIGEST_STALE_DOCUMENT_DAYS: int = 90

    # Report generation & delivery
    REPORTS_OUTPUT_DIR: str = str(PROJECT_ROOT / "backend" / "generated_reports")
    APP_BASE_URL: str = "http://localhost:5173"
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    SMTP_FROM_EMAIL: str = ""
    RESEND_API_KEY: str = ""
    REPORT_RECIPIENT_EMAILS: str = ""
    WEBHOOK_URL: str = ""

    # Scheduler (APScheduler)
    SCHEDULER_ENABLED: bool = True
    SCHEDULER_TIMEZONE: str = "UTC"
    WEEKLY_DIGEST_CRON: str = "0 8 * * mon"
    DAILY_ALERT_ENABLED: bool = True
    DAILY_ALERT_CRON: str = "0 9 * * *"
    
    @property
    def cors_origins_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

    @property
    def report_recipients_list(self) -> List[str]:
        return [e.strip() for e in self.REPORT_RECIPIENT_EMAILS.split(",") if e.strip()]
    
    model_config = SettingsConfigDict(
        env_file=(_ENV_FILE_PATH if _ENV_FILE_PATH.exists() else ".env", "backend/.env", ".env"),
        extra="ignore",
        case_sensitive=True
    )

settings = Settings()
