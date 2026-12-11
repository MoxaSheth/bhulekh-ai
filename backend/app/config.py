from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str
    AREA_TOLERANCE_PCT: float = 5.0

    class Config:
        env_file = ".env"


settings = Settings()
