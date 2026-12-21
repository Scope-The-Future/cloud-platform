import hashlib
import hmac
import json
import time
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4
from app.core.errors import ApiError
from app.infrastructure.stripe_checkout import create_checkout, verify_webhook

ENV = {'STRIPE_SECRET_KEY': 'sk_test_sample', 'STRIPE_WEBHOOK_SECRET': 'whsec_sample', 'STRIPE_SUCCESS_URL': 'http://site.localhost/', 'STRIPE_CANCEL_URL': 'http://site.localhost/'}

class StripeCheckoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_amount_and_idempotency(self):
        order_id = uuid4()
        with patch.dict('os.environ', ENV), patch('stripe.checkout.Session.create', return_value={'id': 'cs_test'}) as create:
            await create_checkout(order_id, Decimal('12.34'), 'USD')
        values = create.call_args.kwargs
        self.assertEqual(values['line_items'][0]['price_data']['unit_amount'], 1234)
        self.assertEqual(values['idempotency_key'], f'checkout:{order_id}')
        self.assertEqual(values['payment_method_types'], ['card'])

    async def test_live_key_rejected(self):
        with patch.dict('os.environ', dict(ENV, STRIPE_SECRET_KEY='sk_live_no')):
            with self.assertRaises(ApiError):
                await create_checkout(uuid4(), Decimal('10.00'), 'USD')

    async def test_webhook_signature(self):
        payload = json.dumps({'id': 'evt_test', 'object': 'event', 'type': 'checkout.session.completed'}).encode()
        stamp = str(int(time.time()))
        digest = hmac.new(b'whsec_sample', stamp.encode() + b'.' + payload, hashlib.sha256).hexdigest()
        with patch.dict('os.environ', ENV):
            self.assertEqual(verify_webhook(payload, f't={stamp},v1={digest}')['id'], 'evt_test')
            with self.assertRaises(ApiError):
                verify_webhook(payload, 't=0,v1=invalid')
