from pydantic import BaseModel, ConfigDict


class ApiSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = ""
    max_runs_per_hour: int = 100
    max_tokens_per_hour: int = 100_000
