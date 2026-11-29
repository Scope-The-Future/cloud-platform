import base64
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from psycopg.rows import dict_row

LOCK = 8182048


def b64int(value):
    return base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, 'big')).rstrip(b'=').decode()


class KeyStore:
    def __init__(self):
        self.dsn = os.environ['DATABASE_URL']
        self.issuer = os.environ['JWT_ISSUER']
        self.encryption_id = os.environ['KEY_ENCRYPTION_ID']
        self.cipher = Fernet(os.environ['KEY_ENCRYPTION_KEY'].encode())
        self.grace = int(os.getenv('KEY_GRACE_DAYS', '7'))
        if self.grace < 1:
            raise ValueError('KEY_GRACE_DAYS must be positive')

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5, options='-c search_path=identity,pg_catalog -c lock_timeout=15000 -c statement_timeout=30000')

    def initialize(self):
        self.rotate(only_if_missing=True)
        # Fail startup if the encryption secret cannot decrypt existing keys.
        with self.connect() as conn:
            for row in conn.execute('SELECT private_encrypted FROM signing_keys WHERE archived_at IS NULL AND issuer=%s', (self.issuer,)):
                self.cipher.decrypt(bytes(row['private_encrypted']))

    def rotate(self, only_if_missing=False, actor=None):
        with self.connect() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            current = conn.execute('SELECT kid FROM signing_keys WHERE is_current AND issuer=%s', (self.issuer,)).fetchone()
            if current and only_if_missing:
                return str(current['kid'])
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            kid = str(uuid.uuid4())
            public = key.public_key().public_numbers()
            jwk = {'kty': 'RSA', 'use': 'sig', 'alg': 'RS256', 'kid': kid,
                   'n': b64int(public.n), 'e': b64int(public.e)}
            pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
            now = datetime.now(timezone.utc)
            conn.execute('UPDATE signing_keys SET is_current=false, not_after=%s WHERE is_current AND issuer=%s',
                         (now + timedelta(days=self.grace), self.issuer))
            conn.execute('INSERT INTO signing_keys (kid, private_encrypted, public_jwk, is_current, issuer, encryption_key_id) VALUES (%s,%s,%s,true,%s,%s)',
                         (kid, self.cipher.encrypt(pem), json.dumps(jwk), self.issuer, self.encryption_id))
            event_id = str(uuid.uuid4())
            payload = {'id': event_id, 'type': 'identity.key.rotated', 'kid': kid,
                       'previous_kid': str(current['kid']) if current else None, 'occurred_at': now.isoformat()}
            conn.execute("INSERT INTO outbox (id,event_type,aggregate_id,payload) VALUES (%s,'identity.key.rotated',%s,%s)",
                         (event_id, kid, json.dumps(payload)))
            conn.execute("INSERT INTO audit_events(actor_user_id,action,outcome,target_type,target_id) VALUES(%s,'identity.key.rotated','success','signing_key',%s)", (actor, kid))
            return kid

    def active(self, conn):
        conn.execute('UPDATE signing_keys SET archived_at=now() WHERE NOT is_current AND not_after <= now() AND archived_at IS NULL')
        rows = conn.execute('SELECT public_jwk FROM signing_keys WHERE issuer=%s AND revoked_at IS NULL AND archived_at IS NULL AND (is_current OR not_after > now()) ORDER BY created_at DESC', (self.issuer,)).fetchall()
        return {'keys': [row['public_jwk'] for row in rows]}

    def jwks(self):
        with self.connect() as conn:
            return self.active(conn)
