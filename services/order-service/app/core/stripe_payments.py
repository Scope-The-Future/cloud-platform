"""Transactional checkout and webhook processing for Stripe test mode."""
from datetime import timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.service import OrderService, now
from app.infrastructure.stripe_checkout import create_checkout, verify_webhook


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
            checkout = await create_checkout(order.id, order.total, order.currency)
            if checkout.livemode or not checkout.id or not checkout.url:
                raise ApiError(502, 'stripe_invalid_response', 'Stripe returned an invalid session')
            order.stripe_session_id = checkout.id
            order.stripe_checkout_url = checkout.url
            return {'checkout_url': checkout.url}

    async def webhook(self, payload: bytes, signature: str) -> None:
        event = verify_webhook(payload, signature)
        if event['livemode'] or event['type'] != 'checkout.session.completed':
            return
        checkout = event['data']['object']
        if checkout.get('payment_status') != 'paid':
            return
        try:
            order_id = UUID(checkout['client_reference_id'])
        except (KeyError, ValueError, TypeError) as exc:
            raise ApiError(400, 'invalid_event', 'Invalid Stripe event') from exc
        async with self.session.begin():
            order = await self.orders._repository.get_for_update(order_id)
            if order is None or not order.stripe_session_id:
                raise ApiError(503, 'order_not_ready', 'Order not ready; retry webhook')
            if (checkout.get('id') != order.stripe_session_id or
                checkout.get('currency', '').upper() != order.currency.upper() or
                checkout.get('amount_total') != int(order.total * 100)):
                raise ApiError(400, 'payment_mismatch', 'Stripe payment does not match order')
            if await self.orders._repository.history_event_exists(event['id']):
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
            order.transaction_id = str(checkout.get('payment_intent') or '')
            order.updated_at = now()
            await self.orders._repository.add_history(order, 'payment', event['id'])
