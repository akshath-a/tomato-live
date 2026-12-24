from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://tomato:tomato_password@localhost:5432/tomato_live"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 1440

    webhook_secret: str = "whsec_aiopen_r2_test"
    webhook_max_age_seconds: int = 300

    enable_eval_hooks: bool = False
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"

    avg_speed_kmh: float = 25.0
    offer_ttl_seconds: int = 30
    rider_alive_ttl_seconds: int = 60


settings = Settings()