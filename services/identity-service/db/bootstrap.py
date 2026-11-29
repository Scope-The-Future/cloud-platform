#!/usr/bin/env python3
"""Bootstrap migrated identity DB; never prints credentials or resets passwords."""
import os
from pathlib import Path

import psycopg
from argon2 import PasswordHasher


def main():
    dsn = os.environ['DATABASE_URL']
    login = os.environ['IDENTITY_ADMIN_LOGIN'].strip().lower()
    password = os.environ['IDENTITY_ADMIN_PASSWORD']
    if not login or len(password) < 16:
        raise ValueError('Admin login is required; password must contain at least 16 characters')
    encoded = PasswordHasher().hash(password)
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        conn.execute('SELECT pg_advisory_xact_lock(%s)', (8182049,))
        version = conn.execute("SELECT version FROM identity.schema_migrations WHERE version=1").fetchone()
        if not version:
            raise RuntimeError('Apply migration 001_identity.sql first')
        # Migration 002 is the authoritative initial catalog. Execute its contents
        # inside this transaction, without its own transaction boundaries.
        if not conn.execute('SELECT 1 FROM identity.schema_migrations WHERE version=2').fetchone():
            seed = (Path(__file__).parent / 'migrations' / '002_roles.sql').read_text()
            seed = seed.removeprefix('BEGIN;').rstrip().removesuffix('COMMIT;')
            conn.execute(seed)
        conn.execute('SET LOCAL search_path=identity,pg_catalog')
        role = conn.execute("SELECT id FROM roles WHERE code='sysadmin' AND context='office_staff' AND requires_mfa=true").fetchone()
        if not role:
            raise RuntimeError('MFA-protected sysadmin role is missing')
        user = conn.execute('SELECT id,status FROM users WHERE login=%s FOR UPDATE', (login,)).fetchone()
        if user:
            assignment = conn.execute("SELECT 1 FROM user_assignments WHERE user_id=%s AND role_id=%s AND scope_type='network' AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>now())", (user[0], role[0])).fetchone()
            if user[1] != 'active' or not assignment:
                raise RuntimeError('Existing login is not an active sysadmin; refusing to elevate or reactivate it')
            print('Admin already exists; password and assignments unchanged.')
            return
        user_id = conn.execute('INSERT INTO users(login,password_hash) VALUES(%s,%s) RETURNING id', (login, encoded)).fetchone()[0]
        conn.execute("INSERT INTO user_assignments(user_id,role_id,context,scope_type) VALUES(%s,%s,'office_staff','network')", (user_id, role[0]))
        conn.execute("INSERT INTO audit_events(action,outcome,target_type,target_id,metadata) VALUES('identity.admin.bootstrap','success','user',%s,'{\"source\":\"bootstrap\"}')", (str(user_id),))
    print('Catalog and administrator created. MFA enrollment is required before privileged access.')


if __name__ == '__main__':
    main()
