from pydantic_settings import BaseSettings
from typing import List
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent

class Settings(BaseSettings):
    PORT: int = 8000
    JWT_SECRET: str = "super_secret_jwt_sign_key_987654321"
    JWT_REFRESH_SECRET: str = "super_secret_refresh_token_key_123456789"
    SMTP_HOST: str = "10.10.0.44"
    SMTP_PORT: int = 25
    SMTP_USER: str = "DEMOSMTP"
    SMTP_PASS: str = "D#m0$mtp"
    SMTP_FROM: str = "nileshdeviting@gmail.com"
    ENVIRONMENT: str = "development"
    ASSESSMENT_DURATION_MINUTES: int = 15
    HR_EMAIL: str = "hr@recruitment.local"

    SUPABASE_URL: str
    SUPABASE_SERVICE_ROLE_KEY: str
    DATABASE_URL: str = ""
    DIRECT_URL: str = ""
    GEMINI_API_KEY: str
    RESEND_API_KEY: str = ""
    FRONTEND_URL: str = "http://localhost:5174"
    ALLOWED_ORIGINS: str = "http://localhost:5173,http://localhost:5174,http://127.0.0.1:5173,http://127.0.0.1:5174"

    def model_post_init(self, __context):
        if isinstance(self.SUPABASE_URL, str):
            self.SUPABASE_URL = self.SUPABASE_URL.strip("\"' ")
        if isinstance(self.SUPABASE_SERVICE_ROLE_KEY, str):
            self.SUPABASE_SERVICE_ROLE_KEY = self.SUPABASE_SERVICE_ROLE_KEY.strip("\"' ")
        if isinstance(self.GEMINI_API_KEY, str):
            self.GEMINI_API_KEY = self.GEMINI_API_KEY.strip("\"' ")
        if isinstance(self.DATABASE_URL, str):
            self.DATABASE_URL = self.DATABASE_URL.strip("\"' ")
        if isinstance(self.FRONTEND_URL, str):
            self.FRONTEND_URL = self.FRONTEND_URL.strip("\"' ")

    @property
    def origins_list(self) -> List[str]:
        return [origin.strip("\"' ") for origin in self.ALLOWED_ORIGINS.split(",") if origin.strip()]

    class Config:
        env_file = os.path.join(BASE_DIR, ".env")
        env_file_encoding = "utf-8"
        extra = "allow"

settings = Settings()
