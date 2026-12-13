-- Роль identity_app предварительно создаётся infra. Выполнять владельцем.
BEGIN;
REVOKE ALL ON SCHEMA identity FROM PUBLIC;
GRANT USAGE ON SCHEMA identity TO identity_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA identity TO identity_app;
REVOKE ALL ON identity.schema_migrations FROM identity_app;
REVOKE UPDATE, DELETE ON identity.audit_events FROM identity_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA identity TO identity_app;
-- Никакие DDL / TRUNCATE / владение объектами runtime не выдаются.
COMMIT;
