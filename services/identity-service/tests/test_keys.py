from sqlalchemy import text
'Run against an EMPTY dedicated PostgreSQL database using TEST_DATABASE_URL.'
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from cryptography.fernet import Fernet, InvalidToken
from app.keys import KeyStore

@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'Dedicated PostgreSQL test database required')
class KeysTest(unittest.TestCase):

    def test_lifecycle(self):
        with patch.dict(os.environ, DATABASE_URL=os.environ['TEST_DATABASE_URL'], JWT_ISSUER='test-identity', KEY_ENCRYPTION_ID='test-v1', KEY_ENCRYPTION_KEY=Fernet.generate_key().decode()):
            store = KeyStore()
            store.initialize()
            original = store.jwks()['keys'][0]['kid']
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda _: store.initialize(), range(4)))
            self.assertEqual([k['kid'] for k in store.jwks()['keys']], [original])
            new = store.rotate()
            self.assertEqual({k['kid'] for k in store.jwks()['keys']}, {original, new})
            with store.connect() as conn:
                row = conn.execute(text('SELECT private_encrypted FROM signing_keys WHERE is_current')).mappings().fetchone()
                encrypted = bytes(row['private_encrypted'])
                self.assertNotIn(b'PRIVATE KEY', encrypted)
                self.assertIn(b'PRIVATE KEY', store.cipher.decrypt(encrypted))
                with self.assertRaises(InvalidToken):
                    Fernet(Fernet.generate_key()).decrypt(encrypted)
                conn.execute(text("UPDATE signing_keys SET created_at=now()-interval '2 days', not_after=now()-interval '1 second' WHERE kid=:p0"), {'p0': original})
            self.assertEqual([k['kid'] for k in store.jwks()['keys']], [new])
            with store.connect() as conn:
                self.assertIsNotNone(conn.execute(text('SELECT archived_at FROM signing_keys WHERE kid=:p0'), {'p0': original}).mappings().fetchone()['archived_at'])
                self.assertEqual(conn.execute(text('SELECT count(*) AS n FROM outbox')).mappings().fetchone()['n'], 2)
