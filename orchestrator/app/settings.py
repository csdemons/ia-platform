import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator


class Settings(BaseModel):
    api_key: SecretStr
    tenant: str = Field(min_length=1)
    principals: list[str] = Field(min_length=1)
    postgres_dsn: SecretStr
    setup_schema: bool = False
    ca_file: Path | None = None

    litellm_url: str
    litellm_key: SecretStr
    embedding_alias: str = Field(min_length=1)
    qdrant_url: str
    qdrant_api_key: SecretStr
    collection: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    vector_name: str | None = None
    min_score: float = Field(allow_inf_nan=False)
    min_margin: float = Field(gt=0, allow_inf_nan=False)
    retrieval_limit: int = Field(default=20, ge=3, le=100)
    max_document_chunks: int = Field(default=512, ge=3, le=2_000)

    default_tokenizer: Path
    reserve_tokenizer: Path
    heavy_tokenizer: Path
    default_context_tokens: int = Field(default=32_768, ge=2_048)
    reserve_context_tokens: int = Field(default=32_768, ge=2_048)
    heavy_context_tokens: int = Field(default=16_384, ge=2_048)
    output_tokens: int = Field(default=2_048, ge=128)
    run_timeout: float = Field(default=600, gt=0, allow_inf_nan=False)
    upstream_timeout: float = Field(default=120, gt=0, allow_inf_nan=False)

    minio_endpoint: str | None = None
    minio_bucket: str | None = None
    minio_access_key: SecretStr | None = None
    minio_secret_key: SecretStr | None = None
    max_object_bytes: int = Field(default=16 * 1024 * 1024, ge=1000, le=64 * 1024 * 1024)

    @field_validator("litellm_url", "qdrant_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = urlsplit(value)
        loopback = url.hostname in ("127.0.0.1", "::1", "localhost")
        if (url.scheme != "https" and not (url.scheme == "http" and loopback)) or (
            not url.hostname or url.username or url.password or url.query or url.fragment
        ):
            raise ValueError("use HTTPS or a local loopback URL")
        return value.rstrip("/") + "/"

    @model_validator(mode="after")
    def validate_combinations(self):
        for secret in (self.api_key, self.postgres_dsn, self.litellm_key, self.qdrant_api_key):
            if not secret.get_secret_value():
                raise ValueError("empty credential")
        if self.output_tokens + 512 >= min(
            self.default_context_tokens, self.reserve_context_tokens, self.heavy_context_tokens,
        ):
            raise ValueError("context must accommodate output and prompt")
        object_settings = (self.minio_endpoint, self.minio_bucket, self.minio_access_key, self.minio_secret_key)
        if any(object_settings) and not all(object_settings):
            raise ValueError("set all MinIO parameters together")
        return self

    @classmethod
    def from_env(cls):
        values = {
            field: os.environ["ORCH_" + field.upper()]
            for field in cls.model_fields if "ORCH_" + field.upper() in os.environ
        }
        if "principals" in values:
            values["principals"] = [s.strip() for s in values["principals"].split(",") if s.strip()]
        return cls.model_validate(values)
