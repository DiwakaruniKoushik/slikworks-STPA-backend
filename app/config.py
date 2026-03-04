# app/config.py

import os
from typing import List
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """
    Environment-aware configuration for STPA Backend
    """

    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "local")
    RAILWAY_ENVIRONMENT: str = os.getenv("RAILWAY_ENVIRONMENT", "")

    # MongoDB
    MONGODB_URI: str = os.getenv(
        "MONGODB_URI",
        os.getenv("MONGOURL", "mongodb://localhost:27017"),
    )
    MONGODB_DATABASE: str = os.getenv("MONGODB_DATABASE", "fmea_db_preview")

    # Supabase
    SUPABASE_URL: str = os.getenv(
        "SUPABASE_URL", "https://vtrfekobfljbubletozj.supabase.co"
    )
    SUPABASE_ANON_KEY: str = os.getenv("SUPABASE_ANON_KEY", "")

    # AI
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
    LHC_IMAGE_MODEL: str = os.getenv("LHC_IMAGE_MODEL", "claude-haiku-4-5-20250929")

    # Server
    PORT: int = int(os.getenv("PORT", "5004"))
    HOST: str = os.getenv("HOST", "0.0.0.0")

    # CORS
    @property
    def cors_origins(self) -> List[str]:
        origins = [
            "http://localhost:3000",
            "http://localhost:3001",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:3001",
        ]
        env = self.RAILWAY_ENVIRONMENT or self.ENVIRONMENT
        if env == "production":
            origins.extend([
                "https://slikworks.app",
                "https://www.slikworks.app",
            ])
        elif env == "preview":
            origins.extend([
                "https://slikworks-frontend.vercel.app",
            ])
        return origins

    CORS_ORIGINS: List[str] = []
    COLLABORATION_BACKEND_URL: str = ""

    @property
    def collaboration_backend_url(self) -> str:
        """
        Dynamically determine collaboration backend URL based on environment.
        Mirrors the FMEDA/HAZOP pattern so local development uses the local
        project-level backend on port 5002.
        """
        env = self.RAILWAY_ENVIRONMENT or self.ENVIRONMENT
        if env == "local":
            return "http://127.0.0.1:5002"
        if env == "preview":
            return "https://slikworks-projectlevel-backend-preview.up.railway.app"
        if env == "production":
            return "https://slikworks-projectlevel-backend-production.up.railway.app"
        # Fallback to local for any unknown env
        return "http://127.0.0.1:5002"

    class Config:
        env_file = ".env"
        case_sensitive = True

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.CORS_ORIGINS = self.cors_origins
        self.COLLABORATION_BACKEND_URL = self.collaboration_backend_url
        env = self.RAILWAY_ENVIRONMENT or self.ENVIRONMENT
        print(f"  STPA Backend Configuration:")
        print(f"   Environment: {env}")
        print(f"   Database: {self.MONGODB_DATABASE}")
        print(f"   Port: {self.PORT}")
        print(f"   Collaboration Backend: {self.COLLABORATION_BACKEND_URL}")


settings = Settings()
