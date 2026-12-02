import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, extra="forbid")
    upstream_mode: Literal["mock", "live", "gateway"] = "mock"
    max_output_tokens: int = Field(512, ge=16, le=4096)
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_api_key: SecretStr | None = None
    gateway_base_url: str = "http://127.0.0.1:8001"
    gateway_api_key: SecretStr | None = None
    gateway_managed_actions: bool = False
    embedding_backend: Literal["local", "openai_compatible"] = "local"
    embedding_base_url: str = "http://127.0.0.1:8080/v1"
    embedding_model: str = "BAAI/bge-m3"
    embedding_api_key: SecretStr | None = None
    retrieval_k: int = Field(6, ge=1, le=14)
    upstream_timeout_seconds: float = Field(45, gt=0, le=180)

    @field_validator("deepseek_base_url", "gateway_base_url", "embedding_base_url")
    @classmethod
    def valid_endpoint(cls, value):
        p = urlsplit(value)
        if (
            p.scheme not in {"http", "https"}
            or not p.hostname
            or p.username
            or p.password
            or p.query
            or p.fragment
        ):
            raise ValueError("服务地址需要 HTTP(S) 基址")
        return value.rstrip("/")

    @classmethod
    def from_env(cls, **overrides):
        env = {**dotenv_values(Path(".env"), interpolate=False), **os.environ}
        values = {name: env[name.upper()] for name in cls.model_fields if env.get(name.upper())}
        return cls.model_validate({**values, **{k: v for k, v in overrides.items() if v is not None}})


def reveal(secret):
    return secret.get_secret_value() if secret else ""
