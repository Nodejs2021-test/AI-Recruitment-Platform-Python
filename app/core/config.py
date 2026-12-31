from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent

class Settings(BaseSettings):
    PORT: int = 8000
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASS: str = ""
    SMTP_FROM: str = ""
    ENVIRONMENT: str = "development"
    APP_NAME: str = "HireDesk"
    ASSESSMENT_DURATION_MINUTES: int = 15
    ASSESSMENT_TOTAL_QUESTIONS: int = 10
    # Keep off until payments exist: it lets candidates give themselves Premium for free.
    PREMIUM_SELF_UPGRADE_ENABLED: bool = False
    HR_EMAIL: str = "hr@recruitment.local"

    SUPABASE_URL: str
    SUPABASE_SERVICE_ROLE_KEY: str
    GEMINI_API_KEY: str
    FRONTEND_URL: str = "http://localhost:5174"
    ALLOWED_ORIGINS: str = "http://localhost:5173,http://localhost:5174,http://127.0.0.1:5173,http://127.0.0.1:5174"

    @field_validator("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "GEMINI_API_KEY", "FRONTEND_URL")
    @classmethod
    def _strip_quotes(cls, value: str) -> str:
        return value.strip("\"' ")

    @property
    def origins_list(self) -> List[str]:
        return [origin.strip("\"' ") for origin in self.ALLOWED_ORIGINS.split(",") if origin.strip()]

    model_config = SettingsConfigDict(
        env_file=os.path.join(BASE_DIR, ".env"),
        env_file_encoding="utf-8",
        extra="allow",
    )

settings = Settings()
