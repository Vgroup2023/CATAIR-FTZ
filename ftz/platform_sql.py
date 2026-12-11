"""SQL for the multi-client layout on PostgreSQL / Supabase (generated into supabase/migrations by tools/make_pg_migration.py).

* schema `platform`: clients, user accounts, sessions, plans/status, platform audit log
* one schema per client (`t_<random>`), created from the stored tenant DDL by the SECURITY DEFINER function `platform.provision_tenant`
  so the application's database role needs no DDL rights: it can call that one function and nothing else can be created through it
* `platform.migrate_tenants()` (owner only) re-applies the stored DDL to every client after an upgrade
"""
from . import db, pgcompat

TENANT_DDL_VERSION = 1


def tenant_ddl():
    cols = [c for c in db.NEW_COLUMNS if c[0] not in db.CONTROL_TABLES]
    return pgcompat.schema_sql(db.TENANT_SCHEMA, cols, tenant=True)


SECURE_FN = """
-- Applies the standard protections to one client's schema (idempotent): row level security, no access for the public API roles,
-- least-privilege rights for the application role, and the append-only guarantees on the audit log, ledger and documents.
CREATE OR REPLACE FUNCTION platform.secure_tenant(p_schema text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE t record;
BEGIN
  IF p_schema !~ '^(t_[0-9a-f]{10}|public)$' THEN RAISE EXCEPTION 'bad tenant schema name'; END IF;
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = p_schema LOOP
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', p_schema, t.tablename);
    EXECUTE format('DROP POLICY IF EXISTS ftz_app_all ON %I.%I', p_schema, t.tablename);
    EXECUTE format('CREATE POLICY ftz_app_all ON %I.%I FOR ALL TO ftz_app USING (true) WITH CHECK (true)', p_schema, t.tablename);
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA %I FROM anon', p_schema);
    EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA %I FROM anon', p_schema);
    EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA %I FROM anon', p_schema);
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA %I FROM authenticated', p_schema);
    EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA %I FROM authenticated', p_schema);
    EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA %I FROM authenticated', p_schema);
  END IF;
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO ftz_app', p_schema);
  EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO ftz_app', p_schema);
  EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO ftz_app', p_schema);
  EXECUTE format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO ftz_app', p_schema);
  EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON %I.audit, %I.movements FROM ftz_app', p_schema, p_schema);
  EXECUTE format('REVOKE DELETE, TRUNCATE ON %I.documents FROM ftz_app', p_schema);
END $$;
REVOKE ALL ON FUNCTION platform.secure_tenant(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION platform.provision_tenant(p_schema text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE d text;
BEGIN
  IF p_schema !~ '^t_[0-9a-f]{10}$' THEN RAISE EXCEPTION 'bad tenant schema name'; END IF;
  IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = p_schema) THEN RAISE EXCEPTION 'tenant schema already exists'; END IF;
  SELECT ddl INTO d FROM platform.tenant_ddl ORDER BY version DESC LIMIT 1;
  IF d IS NULL THEN RAISE EXCEPTION 'tenant DDL is not installed'; END IF;
  EXECUTE format('CREATE SCHEMA %I', p_schema);
  EXECUTE format('SET LOCAL search_path = %I, extensions, pg_catalog', p_schema);
  EXECUTE d;
  PERFORM platform.secure_tenant(p_schema);
END $$;
REVOKE ALL ON FUNCTION platform.provision_tenant(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION platform.provision_tenant(text) TO ftz_app;

-- After an upgrade: install the new DDL (INSERT ... ON CONFLICT above), then run  SELECT platform.migrate_tenants();  as the database owner.
CREATE OR REPLACE FUNCTION platform.migrate_tenants() RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE d text; r record; n integer := 0; s text;
BEGIN
  SELECT ddl INTO d FROM platform.tenant_ddl ORDER BY version DESC LIMIT 1;
  IF d IS NULL THEN RAISE EXCEPTION 'tenant DDL is not installed'; END IF;
  FOR r IN SELECT store FROM platform.orgs LOOP
    s := CASE WHEN r.store = '@default' THEN 'public' ELSE r.store END;
    EXECUTE format('SET LOCAL search_path = %I, extensions, pg_catalog', s);
    EXECUTE d;
    PERFORM platform.secure_tenant(s);
    n := n + 1;
  END LOOP;
  RETURN n;
END $$;
REVOKE ALL ON FUNCTION platform.migrate_tenants() FROM PUBLIC;
"""

PLATFORM_SECURITY = """
DO $$
DECLARE t record;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'platform' LOOP
    EXECUTE format('ALTER TABLE platform.%I ENABLE ROW LEVEL SECURITY', t.tablename);
    IF t.tablename <> 'tenant_ddl' THEN
      EXECUTE format('DROP POLICY IF EXISTS ftz_app_all ON platform.%I', t.tablename);
      EXECUTE format('CREATE POLICY ftz_app_all ON platform.%I FOR ALL TO ftz_app USING (true) WITH CHECK (true)', t.tablename);
    END IF;
  END LOOP;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
    REVOKE ALL ON ALL TABLES IN SCHEMA platform FROM anon;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA platform FROM anon;
    REVOKE ALL ON SCHEMA platform FROM anon;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
    REVOKE ALL ON ALL TABLES IN SCHEMA platform FROM authenticated;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA platform FROM authenticated;
    REVOKE ALL ON SCHEMA platform FROM authenticated;
  END IF;
END $$;
GRANT USAGE ON SCHEMA platform TO ftz_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA platform TO ftz_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA platform TO ftz_app;
REVOKE ALL ON platform.tenant_ddl FROM ftz_app;
REVOKE UPDATE, DELETE, TRUNCATE ON platform.audit FROM ftz_app;
"""


def platform_migration():
    """Everything that creates the platform schema, its provisioning functions and its protections."""
    ddl = tenant_ddl()
    assert "$ddl$" not in ddl
    return ("-- Globlexus FTZ Control: platform (multi-client) layer. Generated by tools/make_pg_migration.py; do not edit by hand.\n"
            "-- Requires the application role from *_ftz_security.sql (ftz_app). Safe to run more than once.\n"
            "CREATE SCHEMA IF NOT EXISTS platform;\n"
            "SET search_path = platform, extensions;\n"
            + pgcompat.schema_sql(db.CONTROL_SCHEMA, [], tenant=False) + "\n"
            "CREATE TABLE IF NOT EXISTS platform.tenant_ddl(version INTEGER PRIMARY KEY, ddl TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now());\n"
            f"INSERT INTO platform.tenant_ddl(version, ddl) VALUES ({TENANT_DDL_VERSION}, $ddl${ddl}$ddl$)\n"
            "  ON CONFLICT (version) DO UPDATE SET ddl = EXCLUDED.ddl, created_at = now();\n"
            + SECURE_FN + PLATFORM_SECURITY)
