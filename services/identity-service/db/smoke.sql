\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path=identity,pg_catalog;
DO $$
DECLARE u uuid; a uuid; r uuid; s uuid; t uuid;
BEGIN
 IF (SELECT count(*) FROM contexts) <> 3 THEN RAISE EXCEPTION 'Expected 3 contexts'; END IF;
 INSERT INTO users(login,password_hash) VALUES('schema-smoke','TEST-NOT-A-REAL-HASH') RETURNING id INTO u;
 SELECT id INTO r FROM roles WHERE code='customer';
 INSERT INTO user_assignments(user_id,role_id,context,scope_type) VALUES(u,r,'customer','self') RETURNING id INTO a;
 INSERT INTO sessions(user_id,assignment_id,auth_version,client_type,expires_at) VALUES(u,a,1,'browser',now()+interval '30 days') RETURNING id INTO s;
 INSERT INTO refresh_tokens(session_id,token_hash,expires_at) VALUES(s,decode(repeat('01',32),'hex'),now()+interval '7 days') RETURNING id INTO t;
 BEGIN
  INSERT INTO refresh_tokens(session_id,token_hash,expires_at) VALUES(s,decode(repeat('02',32),'hex'),now()+interval '7 days');
  RAISE EXCEPTION 'Second live refresh was accepted';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 UPDATE refresh_tokens SET consumed_at=now() WHERE id=t;
 INSERT INTO refresh_tokens(session_id,parent_id,token_hash,expires_at) VALUES(s,t,decode(repeat('02',32),'hex'),now()+interval '7 days');
 BEGIN
  INSERT INTO user_assignments(user_id,role_id,context,scope_type) VALUES(u,r,'customer','network');
  RAISE EXCEPTION 'Invalid scope accepted';
 EXCEPTION WHEN check_violation THEN NULL; END;
 INSERT INTO audit_events(actor_user_id,action,outcome) VALUES(u,'schema.test','success');
 BEGIN
  DELETE FROM audit_events WHERE actor_user_id=u;
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM <> 'Audit events are append-only' THEN RAISE; END IF;
 END;
 IF NOT EXISTS(SELECT 1 FROM audit_events WHERE actor_user_id=u) THEN RAISE EXCEPTION 'Audit protection failed'; END IF;
END $$;
ROLLBACK;
