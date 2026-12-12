from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends

from app.api.dependencies import get_key_service, require_admin
from app.api.schemas import DataResponse, ErrorResponse, HealthResponse, JwksResponse, RotationResponse
from app.core.keys import KeyService

router = APIRouter()


@router.get('/health', response_model=HealthResponse)
async def health() -> dict[str, str]:
    return {'status': 'ok'}


@router.get('/data', response_model=DataResponse)
async def get_data() -> dict[str, str]:
    return {'service': 'identity-service', 'message': 'Привет'}


@router.get('/.well-known/jwks.json', response_model=JwksResponse, response_model_exclude_unset=True)
async def jwks(keys: KeyService = Depends(get_key_service)) -> dict[str, Any]:
    return await keys.jwks()


@router.post('/admin/keys/rotate', response_model=RotationResponse,
             responses={status: {'model': ErrorResponse} for status in (401, 403, 409, 503)})
async def rotate(actor: UUID = Depends(require_admin), keys: KeyService = Depends(get_key_service)) -> dict[str, str]:
    return {'kid': await keys.rotate(actor=actor), 'publication': 'queued'}
