from typing import Literal

from pydantic import BaseModel, ConfigDict


class HealthResponse(BaseModel):
    status: str


class DataResponse(BaseModel):
    service: str
    message: str


class PublicJwk(BaseModel):
    model_config = ConfigDict(extra='allow')
    kty: str
    kid: str
    n: str
    e: str
    use: str | None = None
    alg: str | None = None


class JwksResponse(BaseModel):
    keys: list[PublicJwk]


class RotationResponse(BaseModel):
    kid: str
    publication: Literal['queued']


class ErrorResponse(BaseModel):
    detail: str
