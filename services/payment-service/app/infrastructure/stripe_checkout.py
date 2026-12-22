"""Stripe Checkout adapter. Only test-mode credentials are accepted."""
import asyncio
import os
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

import stripe

from app.core.errors import ApiError


def settings():
    key = os.getenv('STRIPE_SECRET_KEY', '')
    success = os.getenv('STRIPE_SUCCESS_URL', '')
    cancel = os.getenv('STRIPE_CANCEL_URL', '')
    if not key.startswith(('sk_test_', 'rk_test_')):
        raise ApiError(503, 'stripe_not_configured', 'Stripe test mode is not configured')
    for url in (success, cancel):
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ApiError(503, 'stripe_not_configured', 'Stripe return URLs are not configured')
    return key, success, cancel


async def create_checkout(order_id, total, currency):
    key, success, cancel = settings()
    if currency.upper() not in {'RUB', 'USD', 'EUR'} or total <= 0 or total != total.quantize(Decimal('0.01')):
        raise ApiError(400, 'unsupported_currency', 'Unsupported amount or currency')
    try:
        return await asyncio.to_thread(stripe.checkout.Session.create,
            api_key=key, mode='payment', payment_method_types=['card'],
            line_items=[{'price_data': {'currency': currency.lower(), 'unit_amount': int(total * 100),
                                        'product_data': {'name': f'Order {order_id}'}}, 'quantity': 1}],
            client_reference_id=str(order_id), metadata={'order_id': str(order_id)},
            success_url=success, cancel_url=cancel, idempotency_key=f'checkout:{order_id}')
    except stripe.error.StripeError as exc:
        raise ApiError(503, 'stripe_unavailable', 'Stripe is temporarily unavailable') from exc


def verify_webhook(payload: bytes, signature: str):
    secret = os.getenv('STRIPE_WEBHOOK_SECRET', '')
    path = os.getenv('STRIPE_WEBHOOK_SECRET_FILE')
    if path:
        try:
            secret = Path(path).read_text().strip() or secret
        except FileNotFoundError:
            pass
    if not secret.startswith('whsec_'):
        raise ApiError(503, 'stripe_not_configured', 'Stripe webhook secret is not configured')
    try:
        return stripe.Webhook.construct_event(payload, signature, secret)
    except (ValueError, stripe.error.SignatureVerificationError) as exc:
        raise ApiError(400, 'invalid_signature', 'Invalid Stripe webhook') from exc
