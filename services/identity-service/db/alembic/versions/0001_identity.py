"""Create the identity schema with versioned SQLAlchemy definitions."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0001_identity'
down_revision = None
branch_labels = depends_on = None


def upgrade() -> None:
    op.execute(sa.schema.CreateSchema('identity'))
    op.create_table('contexts',
    sa.Column('code', sa.Text(), nullable=False),
    sa.CheckConstraint("code IN ('customer','restaurant_staff','office_staff')"),
    sa.PrimaryKeyConstraint('code'),
    schema='identity'
    )
    op.create_table('outbox',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('event_type', sa.Text(), nullable=False),
    sa.Column('aggregate_id', sa.Text(), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('available_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.CheckConstraint("jsonb_typeof(payload)='object'"),
    sa.CheckConstraint('attempts>=0'),
    sa.PrimaryKeyConstraint('id'),
    schema='identity'
    )
    op.create_index('pending_outbox', 'outbox', ['available_at', 'created_at'], unique=False, schema='identity', postgresql_where=sa.text('published_at IS NULL'))
    op.create_table('permissions',
    sa.Column('code', sa.Text(), nullable=False),
    sa.Column('description', sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint('code'),
    schema='identity'
    )
    op.create_table('restaurants',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    schema='identity'
    )
    op.create_table('signing_keys',
    sa.Column('kid', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('issuer', sa.Text(), nullable=False),
    sa.Column('algorithm', sa.Text(), server_default=sa.text("'RS256'"), nullable=False),
    sa.Column('public_jwk', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('private_encrypted', sa.LargeBinary(), nullable=False),
    sa.Column('encryption_key_id', sa.Text(), nullable=False),
    sa.Column('is_current', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('not_after', sa.DateTime(timezone=True), nullable=True),
    sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("NOT public_jwk ?| ARRAY['d','p','q','dp','dq','qi','oth']"),
    sa.CheckConstraint("algorithm='RS256'"),
    sa.CheckConstraint("jsonb_typeof(public_jwk)='object'"),
    sa.CheckConstraint("public_jwk ?& ARRAY['n','e']"),
    sa.CheckConstraint("public_jwk->>'kid' IS NOT DISTINCT FROM kid::text"),
    sa.CheckConstraint("public_jwk->>'kty' IS NOT DISTINCT FROM 'RSA'"),
    sa.CheckConstraint('NOT is_current OR (not_after IS NULL AND archived_at IS NULL AND revoked_at IS NULL)'),
    sa.CheckConstraint('not_after IS NULL OR not_after>created_at'),
    sa.PrimaryKeyConstraint('kid'),
    schema='identity'
    )
    op.create_index('one_current_key_per_issuer', 'signing_keys', ['issuer'], unique=True, schema='identity', postgresql_where=sa.text('is_current'))
    op.create_table('users',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('login', sa.Text(), nullable=False),
    sa.Column('password_hash', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'active'"), nullable=False),
    sa.Column('auth_version', sa.BigInteger(), server_default=sa.text('1'), nullable=False),
    sa.Column('password_changed_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('active','blocked','disabled')"),
    sa.CheckConstraint('auth_version>0'),
    sa.CheckConstraint('login=lower(btrim(login)) AND length(login)>0'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('login'),
    schema='identity'
    )
    op.create_table('auth_challenges',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('purpose', sa.Text(), nullable=False),
    sa.Column('token_hash', sa.LargeBinary(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.CheckConstraint("purpose IN ('password_reset','email_verify','mfa_login')"),
    sa.CheckConstraint('attempts>=0'),
    sa.CheckConstraint('expires_at>created_at'),
    sa.CheckConstraint('octet_length(token_hash)=32'),
    sa.ForeignKeyConstraint(['user_id'], ['identity.users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token_hash'),
    schema='identity'
    )
    op.create_table('devices',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('restaurant_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('station', sa.Text(), nullable=False),
    sa.Column('credential_hash', sa.LargeBinary(), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'active'"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('rotated_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('active','revoked')"),
    sa.CheckConstraint('octet_length(credential_hash)=32'),
    sa.ForeignKeyConstraint(['restaurant_id'], ['identity.restaurants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('credential_hash'),
    schema='identity'
    )
    op.create_table('mfa_factors',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('secret_encrypted', sa.LargeBinary(), nullable=False),
    sa.Column('encryption_key_id', sa.Text(), nullable=False),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_used_step', sa.BigInteger(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['identity.users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    schema='identity'
    )
    op.create_index('one_active_totp', 'mfa_factors', ['user_id'], unique=True, schema='identity', postgresql_where=sa.text('revoked_at IS NULL'))
    op.create_table('role_groups',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('context', sa.Text(), nullable=False),
    sa.Column('code', sa.Text(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['context'], ['identity.contexts.code'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code'),
    sa.UniqueConstraint('id', 'context'),
    schema='identity'
    )
    op.create_table('mfa_recovery_codes',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('factor_id', sa.Uuid(), nullable=False),
    sa.Column('code_hash', sa.LargeBinary(), nullable=False),
    sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint('octet_length(code_hash)=32'),
    sa.ForeignKeyConstraint(['factor_id'], ['identity.mfa_factors.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code_hash'),
    schema='identity'
    )
    op.create_table('roles',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('group_id', sa.Uuid(), nullable=False),
    sa.Column('context', sa.Text(), nullable=False),
    sa.Column('code', sa.Text(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('requires_mfa', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.ForeignKeyConstraint(['group_id', 'context'], ['identity.role_groups.id', 'identity.role_groups.context'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code'),
    sa.UniqueConstraint('id', 'context'),
    schema='identity'
    )
    op.create_table('role_permissions',
    sa.Column('role_id', sa.Uuid(), nullable=False),
    sa.Column('permission_code', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['permission_code'], ['identity.permissions.code'], ),
    sa.ForeignKeyConstraint(['role_id'], ['identity.roles.id'], ),
    sa.PrimaryKeyConstraint('role_id', 'permission_code'),
    schema='identity'
    )
    op.create_table('user_assignments',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('role_id', sa.Uuid(), nullable=False),
    sa.Column('context', sa.Text(), nullable=False),
    sa.Column('scope_type', sa.Text(), nullable=False),
    sa.Column('restaurant_id', sa.Uuid(), nullable=True),
    sa.Column('granted_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(context='customer' AND scope_type='self' AND restaurant_id IS NULL) OR (context='restaurant_staff' AND scope_type='restaurant' AND restaurant_id IS NOT NULL) OR (context='office_staff' AND scope_type='network' AND restaurant_id IS NULL)"),
    sa.CheckConstraint("scope_type IN ('self','restaurant','network')"),
    sa.CheckConstraint('expires_at IS NULL OR expires_at>created_at'),
    sa.ForeignKeyConstraint(['granted_by'], ['identity.users.id'], ),
    sa.ForeignKeyConstraint(['restaurant_id'], ['identity.restaurants.id'], ),
    sa.ForeignKeyConstraint(['role_id', 'context'], ['identity.roles.id', 'identity.roles.context'], ),
    sa.ForeignKeyConstraint(['user_id'], ['identity.users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id', 'user_id'),
    schema='identity'
    )
    op.create_index('unique_active_assignment', 'user_assignments', ['user_id', 'role_id', sa.literal_column("coalesce(restaurant_id,'00000000-0000-0000-0000-000000000000'::uuid)")], unique=True, schema='identity', postgresql_where=sa.text('revoked_at IS NULL'))
    op.create_table('sessions',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('assignment_id', sa.Uuid(), nullable=False),
    sa.Column('auth_version', sa.BigInteger(), nullable=False),
    sa.Column('client_type', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('mfa_verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoke_reason', sa.Text(), nullable=True),
    sa.Column('ip', postgresql.INET(), nullable=True),
    sa.Column('user_agent', sa.Text(), nullable=True),
    sa.CheckConstraint("client_type IN ('browser','pos')"),
    sa.CheckConstraint('auth_version>0'),
    sa.CheckConstraint('expires_at>created_at'),
    sa.ForeignKeyConstraint(['assignment_id', 'user_id'], ['identity.user_assignments.id', 'identity.user_assignments.user_id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['identity.users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    schema='identity'
    )
    op.create_index('sessions_user_active', 'sessions', ['user_id'], unique=False, schema='identity', postgresql_where=sa.text('revoked_at IS NULL'))
    op.create_table('audit_events',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('actor_user_id', sa.Uuid(), nullable=True),
    sa.Column('actor_device_id', sa.Uuid(), nullable=True),
    sa.Column('session_id', sa.Uuid(), nullable=True),
    sa.Column('action', sa.Text(), nullable=False),
    sa.Column('outcome', sa.Text(), nullable=False),
    sa.Column('target_type', sa.Text(), nullable=True),
    sa.Column('target_id', sa.Text(), nullable=True),
    sa.Column('restaurant_id', sa.Uuid(), nullable=True),
    sa.Column('request_id', sa.Uuid(), nullable=True),
    sa.Column('ip', postgresql.INET(), nullable=True),
    sa.Column('metadata', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.CheckConstraint("jsonb_typeof(metadata)='object'"),
    sa.CheckConstraint("outcome IN ('success','failure','denied')"),
    sa.ForeignKeyConstraint(['actor_device_id'], ['identity.devices.id'], ),
    sa.ForeignKeyConstraint(['actor_user_id'], ['identity.users.id'], ),
    sa.ForeignKeyConstraint(['restaurant_id'], ['identity.restaurants.id'], ),
    sa.ForeignKeyConstraint(['session_id'], ['identity.sessions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    schema='identity'
    )
    op.create_index('audit_actor', 'audit_events', ['actor_user_id', 'occurred_at'], unique=False, schema='identity')
    op.create_index('audit_time', 'audit_events', ['occurred_at'], unique=False, schema='identity')
    op.create_table('refresh_tokens',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('session_id', sa.Uuid(), nullable=False),
    sa.Column('token_hash', sa.LargeBinary(), nullable=False),
    sa.Column('parent_id', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint('expires_at>created_at'),
    sa.CheckConstraint('octet_length(token_hash)=32'),
    sa.CheckConstraint('parent_id IS NULL OR parent_id<>id'),
    sa.ForeignKeyConstraint(['parent_id', 'session_id'], ['identity.refresh_tokens.id', 'identity.refresh_tokens.session_id'], ),
    sa.ForeignKeyConstraint(['session_id'], ['identity.sessions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id', 'session_id'),
    sa.UniqueConstraint('parent_id'),
    sa.UniqueConstraint('token_hash'),
    schema='identity'
    )
    op.create_index('one_live_refresh', 'refresh_tokens', ['session_id'], unique=True, schema='identity', postgresql_where=sa.text('consumed_at IS NULL AND revoked_at IS NULL'))
    op.create_index('refresh_expiry', 'refresh_tokens', ['expires_at'], unique=False, schema='identity')
    op.create_table('revoked_access_tokens',
    sa.Column('jti', sa.Uuid(), nullable=False),
    sa.Column('session_id', sa.Uuid(), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['session_id'], ['identity.sessions.id'], ),
    sa.PrimaryKeyConstraint('jti'),
    schema='identity'
    )
    op.create_index('revoked_access_expiry', 'revoked_access_tokens', ['expires_at'], unique=False, schema='identity')
    # PostgreSQL trigger functions have no portable Alembic operation.
    op.execute(sa.DDL("""
        CREATE FUNCTION identity.reject_audit_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Audit events are append-only';
        END;
        $$
    """))
    op.execute(sa.DDL("""
        CREATE TRIGGER audit_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON identity.audit_events
        FOR EACH STATEMENT EXECUTE FUNCTION identity.reject_audit_mutation()
    """))


def downgrade() -> None:
    raise RuntimeError('Identity contains credentials and audit history; destructive downgrade is disabled')
