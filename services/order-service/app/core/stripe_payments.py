"""Keep order ownership, payment state and the kitchen outbox transactional."""
import os
from datetime import timedelta

import httpx
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.service import OrderService, now



class StripePaymentService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.orders = OrderService(session)

    async def checkout(self, order_id: UUID, guest_id: str) -> dict[str, str]:
        async with self.session.begin():
            order = await self.orders._repository.get_for_update(order_id)
            self.orders._require_guest(order, guest_id)
            self.orders._validate_payable(order)
            if order.stripe_session_id and order.stripe_checkout_url:
                return {'checkout_url': order.stripe_checkout_url}
            token = os.getenv('PAYMENT_SERVICE_TOKEN')
            if not token:
                raise ApiError(503, 'payment_not_configured', 'Payment service is not configured')
            url = os.getenv('STRIPE_PAYMENT_SERVICE_URL', 'http://payment-service:8000')
            try:
                async with httpx.AsyncClient(timeout=8) as client:
                    response = await client.post(
                        f'{url}/internal/v1/checkouts',
                        headers={'X-Payment-Token': token},
                        json={'order_id': str(order.id), 'total': str(order.total), 'currency': order.currency},
                    )
                response.raise_for_status()
                checkout = response.json()
                session_id = checkout['session_id']
                checkout_url = checkout['checkout_url']
                if not session_id.startswith('cs_test_') or not checkout_url.startswith('https://checkout.stripe.com/'):
                    raise ValueError('Invalid checkout')
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ApiError(503, 'payment_unavailable', 'Payment service is temporarily unavailable') from exc
            order.stripe_session_id = session_id
            order.stripe_checkout_url = checkout_url
            return {'checkout_url': checkout_url}

    async def confirm(self, *, order_id: UUID, session_id: str, currency: str,
                      amount_minor: int, event_id: str, transaction_id: str) -> None:
        async with self.session.begin():
            order = await self.orders._repository.get_for_update(order_id)
            if order is None or not order.stripe_session_id:
                raise ApiError(503, 'order_not_ready', 'Order not ready; retry webhook')
            if (session_id != order.stripe_session_id or
                currency.upper() != order.currency.upper() or
                amount_minor != int(order.total * 100)):
                raise ApiError(400, 'payment_mismatch', 'Stripe payment does not match order')
            if await self.orders._repository.history_event_exists(event_id):
                return
            if order.payment_status == 'paid':
                return
            if order.status != 'new' or now() > order.pay_deadline:
                order.payment_status = 'refund_pending'
            else:
                order.payment_status = 'paid'
                order.status = 'sent_to_kitchen'
                order.confirm_deadline = now() + timedelta(seconds=900)
                await self.orders._add_paid_outbox(order)
            order.transaction_id = transaction_id
            order.updated_at = now()
            await self.orders._repository.add_history(order, 'payment', event_id)
