from sqlalchemy import text
from app.database import build_engine
import base64
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
LOCK = 8182048

def b64int(value):
    return base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, 'big')).rstrip(b'=').decode()

class KeyStore:

    def __init__(self):
        self.engine = build_engine(os.environ['DATABASE_URL'])
        self.issuer = os.environ['JWT_ISSUER']
        self.encryption_id = os.environ['KEY_ENCRYPTION_ID']
        self.cipher = Fernet(os.environ['KEY_ENCRYPTION_KEY'].encode())
        self.grace = int(os.getenv('KEY_GRACE_DAYS', '7'))
        if self.grace < 1:
            raise ValueError('KEY_GRACE_DAYS must be positive')

    def connect(self):
        return self.engine.begin()

    def initialize(self):
        self.rotate(only_if_missing=True)
        with self.connect() as conn:
            for row in conn.execute(text('SELECT private_encrypted FROM signing_keys WHERE archived_at IS NULL AND issuer=:p0'), {'p0': self.issuer}).mappings():
                self.cipher.decrypt(bytes(row['private_encrypted']))

    def rotate(self, only_if_missing=False, actor=None):
        with self.connect() as conn:
            conn.execute(text('SELECT pg_advisory_xact_lock(:p0)'), {'p0': LOCK})
            current = conn.execute(text('SELECT kid FROM signing_keys WHERE is_current AND issuer=:p0'), {'p0': self.issuer}).mappings().fetchone()
            if current and only_if_missing:
                return str(current['kid'])
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            kid = str(uuid.uuid4())
            public = key.public_key().public_numbers()
            jwk = {'kty': 'RSA', 'use': 'sig', 'alg': 'RS256', 'kid': kid, 'n': b64int(public.n), 'e': b64int(public.e)}
            pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            now = datetime.now(timezone.utc)
            conn.execute(text('UPDATE signing_keys SET is_current=false, not_after=:p0 WHERE is_current AND issuer=:p1'), {'p0': now + timedelta(days=self.grace), 'p1': self.issuer})
            conn.execute(text('INSERT INTO signing_keys (kid, private_encrypted, public_jwk, is_current, issuer, encryption_key_id) VALUES (:p0,:p1,:p2,true,:p3,:p4)'), {'p0': kid, 'p1': self.cipher.encrypt(pem), 'p2': json.dumps(jwk), 'p3': self.issuer, 'p4': self.encryption_id})
            event_id = str(uuid.uuid4())
            payload = {'id': event_id, 'type': 'identity.key.rotated', 'kid': kid, 'previous_kid': str(current['kid']) if current else None, 'occurred_at': now.isoformat()}
            conn.execute(text("INSERT INTO outbox (id,event_type,aggregate_id,payload) VALUES (:p0,'identity.key.rotated',:p1,:p2)"), {'p0': event_id, 'p1': kid, 'p2': json.dumps(payload)})
            conn.execute(text("INSERT INTO audit_events(actor_user_id,action,outcome,target_type,target_id) VALUES(:p0,'identity.key.rotated','success','signing_key',:p1)"), {'p0': actor, 'p1': kid})
            return kid

    def active(self, conn):
        conn.execute(text('UPDATE signing_keys SET archived_at=now() WHERE NOT is_current AND not_after <= now() AND archived_at IS NULL'))
        rows = conn.execute(text('SELECT public_jwk FROM signing_keys WHERE issuer=:p0 AND revoked_at IS NULL AND archived_at IS NULL AND (is_current OR not_after > now()) ORDER BY created_at DESC'), {'p0': self.issuer}).mappings().fetchall()
        return {'keys': [row['public_jwk'] for row in rows]}

    def jwks(self):
        with self.connect() as conn:
            return self.active(conn)
