import hmac
import os
from decimal import Decimal
from uuid import UUID

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.errors import ApiError
from app.infrastructure.stripe_checkout import create_checkout, verify_webhook

app = FastAPI()


@app.exception_handler(ApiError)
async def api_error(request: Request, error: ApiError):
    return JSONResponse(status_code=error.status_code, content={'message': error.message})


def payment_token():
    token = os.getenv('PAYMENT_SERVICE_TOKEN')
    if not token:
        raise ApiError(503, 'payment_not_configured', 'Payment service is not configured')
    return token


class CheckoutRequest(BaseModel):
    order_id: UUID
    total: Decimal = Field(gt=0)
    currency: str = Field(min_length=3, max_length=3)


@app.post('/internal/v1/checkouts')
async def checkout(payload: CheckoutRequest, token: str = Header(default='', alias='X-Payment-Token')):
    if not hmac.compare_digest(token.encode(), payment_token().encode()):
        raise ApiError(401, 'unauthorized', 'Invalid payment service token')
    session = await create_checkout(payload.order_id, payload.total, payload.currency)
    if session.livemode or not session.id or not session.url:
        raise ApiError(502, 'stripe_invalid_response', 'Stripe returned an invalid session')
    return {'session_id': session.id, 'checkout_url': session.url}


@app.post('/api/v1/stripe/webhook')
async def webhook(request: Request, signature: str = Header(default='', alias='Stripe-Signature')):
    payload = bytearray()
    async for chunk in request.stream():
        payload.extend(chunk)
        if len(payload) > 262144:
            raise ApiError(413, 'body_too_large', 'Webhook body too large')
    event = verify_webhook(bytes(payload), signature)
    if event['livemode'] or event['type'] != 'checkout.session.completed':
        return {'received': True}
    session = event['data']['object']
    if session.get('payment_status') != 'paid':
        return {'received': True}
    order_url = os.getenv('ORDER_SERVICE_URL', 'http://order-service:8000')
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f'{order_url}/internal/v1/payment-confirmations',
                headers={'X-Payment-Token': payment_token()},
                json={
                    'order_id': session.get('client_reference_id'),
                    'session_id': session.get('id'),
                    'currency': session.get('currency'),
                    'amount_minor': session.get('amount_total'),
                    'event_id': event['id'],
                    'transaction_id': session.get('payment_intent') or '',
                },
            )
    except httpx.RequestError as exc:
        raise ApiError(503, 'order_unavailable', 'Order service is unavailable') from exc
    if response.status_code in (400, 422):
        raise ApiError(400, 'invalid_confirmation', 'Order rejected payment confirmation')
    if not response.is_success:
        raise ApiError(503, 'order_unavailable', 'Order could not process payment confirmation')
    return {'received': True}
