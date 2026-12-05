"""Application configuration loaded from environment variables or a .env file."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings shared by backend services."""

    GROQ_API_KEY: str
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    GITHUB_TOKEN: str | None = None
    E2B_API_KEY: str | None = None
    DATABASE_URL: str = "./reposentry.db"
    CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://localhost:3000",
    ]

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
