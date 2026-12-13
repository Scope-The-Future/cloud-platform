BEGIN;
CREATE SCHEMA identity;
SET LOCAL search_path = identity, pg_catalog;
CREATE TABLE schema_migrations(version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE users (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), login text NOT NULL CHECK(login=lower(btrim(login)) AND length(login)>0),
 password_hash text NOT NULL, status text NOT NULL DEFAULT 'active' CHECK(status IN ('active','blocked','disabled')),
 auth_version bigint NOT NULL DEFAULT 1 CHECK(auth_version>0), password_changed_at timestamptz NOT NULL DEFAULT now(),
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(), UNIQUE(login)
);
CREATE TABLE restaurants(id uuid PRIMARY KEY, name text NOT NULL, active boolean NOT NULL DEFAULT true);
CREATE TABLE contexts(code text PRIMARY KEY CHECK(code IN ('customer','restaurant_staff','office_staff')));
CREATE TABLE role_groups(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), context text NOT NULL REFERENCES contexts(code), code text NOT NULL UNIQUE, name text NOT NULL, UNIQUE(id,context));
CREATE TABLE roles(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), group_id uuid NOT NULL, context text NOT NULL, code text NOT NULL UNIQUE, name text NOT NULL, requires_mfa boolean NOT NULL DEFAULT false,
 FOREIGN KEY(group_id,context) REFERENCES role_groups(id,context), UNIQUE(id,context));
CREATE TABLE permissions(code text PRIMARY KEY, description text NOT NULL);
CREATE TABLE role_permissions(role_id uuid NOT NULL REFERENCES roles(id), permission_code text NOT NULL REFERENCES permissions(code), PRIMARY KEY(role_id,permission_code));
CREATE TABLE user_assignments(
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL REFERENCES users(id), role_id uuid NOT NULL,
 context text NOT NULL, scope_type text NOT NULL CHECK(scope_type IN ('self','restaurant','network')), restaurant_id uuid REFERENCES restaurants(id),
 granted_by uuid REFERENCES users(id), created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz, revoked_at timestamptz,
 FOREIGN KEY(role_id,context) REFERENCES roles(id,context), UNIQUE(id,user_id),
 CHECK((context='customer' AND scope_type='self' AND restaurant_id IS NULL) OR (context='restaurant_staff' AND scope_type='restaurant' AND restaurant_id IS NOT NULL) OR (context='office_staff' AND scope_type='network' AND restaurant_id IS NULL)),
 CHECK(expires_at IS NULL OR expires_at>created_at)
);
CREATE UNIQUE INDEX unique_active_assignment ON user_assignments(user_id,role_id,coalesce(restaurant_id,'00000000-0000-0000-0000-000000000000'::uuid)) WHERE revoked_at IS NULL;
CREATE TABLE sessions(
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL REFERENCES users(id), assignment_id uuid NOT NULL,
 auth_version bigint NOT NULL CHECK(auth_version>0), client_type text NOT NULL CHECK(client_type IN ('browser','pos')),
 created_at timestamptz NOT NULL DEFAULT now(), last_seen_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
 mfa_verified_at timestamptz, revoked_at timestamptz, revoke_reason text, ip inet, user_agent text,
 FOREIGN KEY(assignment_id,user_id) REFERENCES user_assignments(id,user_id), CHECK(expires_at>created_at)
);
CREATE INDEX sessions_user_active ON sessions(user_id) WHERE revoked_at IS NULL;
CREATE TABLE refresh_tokens(
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), session_id uuid NOT NULL REFERENCES sessions(id), token_hash bytea NOT NULL UNIQUE CHECK(octet_length(token_hash)=32),
 parent_id uuid UNIQUE, created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, consumed_at timestamptz, revoked_at timestamptz,
 UNIQUE(id,session_id), FOREIGN KEY(parent_id,session_id) REFERENCES refresh_tokens(id,session_id), CHECK(expires_at>created_at), CHECK(parent_id IS NULL OR parent_id<>id)
);
CREATE UNIQUE INDEX one_live_refresh ON refresh_tokens(session_id) WHERE consumed_at IS NULL AND revoked_at IS NULL;
CREATE INDEX refresh_expiry ON refresh_tokens(expires_at);
CREATE TABLE mfa_factors(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL REFERENCES users(id), secret_encrypted bytea NOT NULL, encryption_key_id text NOT NULL, confirmed_at timestamptz, revoked_at timestamptz, last_used_step bigint, created_at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX one_active_totp ON mfa_factors(user_id) WHERE revoked_at IS NULL;
CREATE TABLE mfa_recovery_codes(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), factor_id uuid NOT NULL REFERENCES mfa_factors(id), code_hash bytea NOT NULL UNIQUE CHECK(octet_length(code_hash)=32), used_at timestamptz);
CREATE TABLE auth_challenges(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL REFERENCES users(id), purpose text NOT NULL CHECK(purpose IN ('password_reset','email_verify','mfa_login')), token_hash bytea NOT NULL UNIQUE CHECK(octet_length(token_hash)=32), created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, consumed_at timestamptz, attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0), CHECK(expires_at>created_at));
CREATE TABLE signing_keys(kid uuid PRIMARY KEY DEFAULT gen_random_uuid(), issuer text NOT NULL, algorithm text NOT NULL DEFAULT 'RS256' CHECK(algorithm='RS256'), public_jwk jsonb NOT NULL,
 private_encrypted bytea NOT NULL, encryption_key_id text NOT NULL, is_current boolean NOT NULL DEFAULT false,
 created_at timestamptz NOT NULL DEFAULT now(), not_after timestamptz, archived_at timestamptz, revoked_at timestamptz,
 CHECK(jsonb_typeof(public_jwk)='object'), CHECK(public_jwk->>'kty' IS NOT DISTINCT FROM 'RSA'), CHECK(public_jwk->>'kid' IS NOT DISTINCT FROM kid::text),
 CHECK(public_jwk ?& ARRAY['n','e']), CHECK(NOT public_jwk ?| ARRAY['d','p','q','dp','dq','qi','oth']),
 CHECK(NOT is_current OR (not_after IS NULL AND archived_at IS NULL AND revoked_at IS NULL)), CHECK(not_after IS NULL OR not_after>created_at));
CREATE UNIQUE INDEX one_current_key_per_issuer ON signing_keys(issuer) WHERE is_current;
CREATE TABLE revoked_access_tokens(jti uuid PRIMARY KEY, session_id uuid REFERENCES sessions(id), expires_at timestamptz NOT NULL, reason text NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX revoked_access_expiry ON revoked_access_tokens(expires_at);
CREATE TABLE devices(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), restaurant_id uuid NOT NULL REFERENCES restaurants(id), name text NOT NULL, station text NOT NULL, credential_hash bytea NOT NULL UNIQUE CHECK(octet_length(credential_hash)=32), status text NOT NULL DEFAULT 'active' CHECK(status IN ('active','revoked')), created_at timestamptz NOT NULL DEFAULT now(), rotated_at timestamptz);
CREATE TABLE audit_events(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, occurred_at timestamptz NOT NULL DEFAULT now(), actor_user_id uuid REFERENCES users(id), actor_device_id uuid REFERENCES devices(id), session_id uuid REFERENCES sessions(id), action text NOT NULL, outcome text NOT NULL CHECK(outcome IN ('success','failure','denied')), target_type text, target_id text, restaurant_id uuid REFERENCES restaurants(id), request_id uuid, ip inet, metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK(jsonb_typeof(metadata)='object'));
CREATE INDEX audit_time ON audit_events(occurred_at);
CREATE INDEX audit_actor ON audit_events(actor_user_id,occurred_at);
CREATE TABLE outbox(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), event_type text NOT NULL, aggregate_id text NOT NULL, payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'), created_at timestamptz NOT NULL DEFAULT now(), available_at timestamptz NOT NULL DEFAULT now(), published_at timestamptz, attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0), last_error text);
CREATE INDEX pending_outbox ON outbox(available_at,created_at) WHERE published_at IS NULL;
CREATE FUNCTION reject_audit_mutation() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'Audit events are append-only'; END $$;
CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_events FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();
INSERT INTO schema_migrations(version) VALUES(1);
COMMIT;
