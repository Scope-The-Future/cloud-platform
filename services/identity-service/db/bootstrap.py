from sqlalchemy import text
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import build_engine
'Bootstrap migrated identity DB; never prints credentials or resets passwords.'
import os
from pathlib import Path
from argon2 import PasswordHasher

def main():
    dsn = os.environ['DATABASE_URL']
    login = os.environ['IDENTITY_ADMIN_LOGIN'].strip().lower()
    password = os.environ['IDENTITY_ADMIN_PASSWORD']
    if not login or len(password) < 16:
        raise ValueError('Admin login is required; password must contain at least 16 characters')
    encoded = PasswordHasher().hash(password)
    with build_engine(dsn).begin() as conn:
        conn.execute(text('SELECT pg_advisory_xact_lock(:p0)'), {'p0': 8182049})
        version = conn.execute(text('SELECT version FROM identity.schema_migrations WHERE version=1')).fetchone()
        if not version:
            raise RuntimeError('Apply migration 001_identity.sql first')
        if not conn.execute(text('SELECT 1 FROM identity.schema_migrations WHERE version=2')).fetchone():
            seed = (Path(__file__).parent / 'migrations' / '002_roles.sql').read_text()
            seed = seed.removeprefix('BEGIN;').rstrip().removesuffix('COMMIT;')
            for statement in seed.split(';'):
                if statement.strip():
                    conn.execute(text(statement))
        conn.execute(text('SET LOCAL search_path=identity,pg_catalog'))
        role = conn.execute(text("SELECT id FROM roles WHERE code='sysadmin' AND context='office_staff' AND requires_mfa=true")).fetchone()
        if not role:
            raise RuntimeError('MFA-protected sysadmin role is missing')
        user = conn.execute(text('SELECT id,status FROM users WHERE login=:p0 FOR UPDATE'), {'p0': login}).fetchone()
        if user:
            assignment = conn.execute(text("SELECT 1 FROM user_assignments WHERE user_id=:p0 AND role_id=:p1 AND scope_type='network' AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>now())"), {'p0': user[0], 'p1': role[0]}).fetchone()
            if user[1] != 'active' or not assignment:
                raise RuntimeError('Existing login is not an active sysadmin; refusing to elevate or reactivate it')
            print('Admin already exists; password and assignments unchanged.')
            return
        user_id = conn.execute(text('INSERT INTO users(login,password_hash) VALUES(:p0,:p1) RETURNING id'), {'p0': login, 'p1': encoded}).fetchone()[0]
        conn.execute(text("INSERT INTO user_assignments(user_id,role_id,context,scope_type) VALUES(:p0,:p1,'office_staff','network')"), {'p0': user_id, 'p1': role[0]})
        conn.execute(text('INSERT INTO audit_events(action,outcome,target_type,target_id,metadata) VALUES(\'identity.admin.bootstrap\',\'success\',\'user\',:p0,\'{"source":"bootstrap"}\')'), {'p0': str(user_id)})
    print('Catalog and administrator created. MFA enrollment is required before privileged access.')
if __name__ == '__main__':
    main()
