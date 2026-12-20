import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime

from . import pgcompat
from .rules import DEFAULT_SETTINGS

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS zones(
  id INTEGER PRIMARY KEY, zone_no TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  grantee TEXT, port_code TEXT, address TEXT);
CREATE TABLE IF NOT EXISTS parties(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, ident TEXT, address TEXT);
CREATE TABLE IF NOT EXISTS admissions(
  id INTEGER PRIMARY KEY, doc_no TEXT UNIQUE NOT NULL, zone_id INTEGER, operator_id INTEGER,
  importer_id INTEGER, carrier_id INTEGER, transport_mode TEXT, transport_doc TEXT,
  vessel_voyage TEXT, port_of_entry TEXT, entry_date TEXT, inbond_ref TEXT,
  census_stat INTEGER DEFAULT 0, status TEXT NOT NULL DEFAULT 'draft', cbp_ref TEXT,
  remarks TEXT, created_by TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS admission_lines(
  id INTEGER PRIMARY KEY, admission_id INTEGER NOT NULL REFERENCES admissions(id),
  line_no INTEGER, description TEXT, htsus TEXT, coo TEXT, qty REAL, uom TEXT, value REAL,
  zone_status TEXT, duty_rate REAL, marks TEXT, location TEXT);
CREATE TABLE IF NOT EXISTS lots(
  id INTEGER PRIMARY KEY, lot_no TEXT UNIQUE NOT NULL, admission_id INTEGER, line_id INTEGER,
  zone_id INTEGER, description TEXT, htsus TEXT, coo TEXT, uom TEXT, zone_status TEXT,
  unit_value REAL, duty_rate REAL, qty_admitted REAL, qty_on_hand REAL, qty_out REAL DEFAULT 0,
  location TEXT, parent_lot_id INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS movements(
  id INTEGER PRIMARY KEY, ts TEXT, lot_id INTEGER, kind TEXT, qty REAL, value REAL,
  ref_type TEXT, ref_no TEXT, note TEXT, user TEXT, duty REAL);
CREATE TABLE IF NOT EXISTS permits(
  id INTEGER PRIMARY KEY, permit_no TEXT UNIQUE NOT NULL, zone_id INTEGER, operator_id INTEGER,
  kind TEXT, activities TEXT, description TEXT, valid_from TEXT, valid_to TEXT,
  status TEXT NOT NULL DEFAULT 'draft', cbp_ref TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS activities(
  id INTEGER PRIMARY KEY, act_no TEXT UNIQUE NOT NULL, permit_id INTEGER, lot_id INTEGER,
  kind TEXT, qty REAL, output_qty REAL, output_desc TEXT, output_htsus TEXT, output_lot_id INTEGER,
  performed_on TEXT, location TEXT, note TEXT, expected_return TEXT, returned_qty REAL DEFAULT 0,
  returned_on TEXT, status TEXT, created_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS inbonds(
  id INTEGER PRIMARY KEY, doc_no TEXT UNIQUE NOT NULL, cbp_inbond_no TEXT, type TEXT NOT NULL,
  zone_id INTEGER, carrier_id INTEGER, consignee_id INTEGER, surety_id INTEGER, bond_ref TEXT,
  mode TEXT, origin_port TEXT, dest_port TEXT, bl_no TEXT, issued_date TEXT, due_date TEXT,
  status TEXT NOT NULL DEFAULT 'issued', arrival_date TEXT, entry_no TEXT, export_date TEXT,
  export_carrier TEXT, foreign_dest TEXT, closed_date TEXT, remarks TEXT,
  created_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS inbond_lines(
  id INTEGER PRIMARY KEY, inbond_id INTEGER NOT NULL REFERENCES inbonds(id), line_no INTEGER,
  lot_id INTEGER, description TEXT, htsus TEXT, coo TEXT, qty REAL, uom TEXT, value REAL,
  zone_status TEXT);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, ts TEXT, user TEXT, action TEXT, entity TEXT, entity_id TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE NOT NULL, email TEXT COLLATE NOCASE,
  password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', is_demo INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT, last_login TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
  created_at TEXT, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reset_tokens(
  id INTEGER PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
  created_at TEXT, expires_at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS parts(
  id INTEGER PRIMARY KEY, part_no TEXT UNIQUE COLLATE NOCASE NOT NULL, description TEXT, htsus TEXT, coo TEXT,
  uom TEXT, uom2 TEXT, conv REAL, duty_rate REAL, default_status TEXT, pga_agencies TEXT,
  active INTEGER NOT NULL DEFAULT 1, source TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS wms_receipts(
  id INTEGER PRIMARY KEY, receipt_no TEXT NOT NULL, part_no TEXT NOT NULL COLLATE NOCASE, qty REAL NOT NULL, uom TEXT,
  received_on TEXT, ref TEXT COLLATE NOCASE, source TEXT, imported_at TEXT, UNIQUE(receipt_no, part_no));
CREATE TABLE IF NOT EXISTS wms_inventory(
  id INTEGER PRIMARY KEY, snapshot_on TEXT NOT NULL, part_no TEXT NOT NULL COLLATE NOCASE, qty REAL NOT NULL, uom TEXT,
  source TEXT, imported_at TEXT, UNIQUE(snapshot_on, part_no));
CREATE TABLE IF NOT EXISTS api_tokens(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, created_by TEXT, created_at TEXT,
  last_used TEXT, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS erp_links(
  id INTEGER PRIMARY KEY, client TEXT NOT NULL, party_id INTEGER, system TEXT NOT NULL, url TEXT NOT NULL, method TEXT NOT NULL DEFAULT 'api',
  notes TEXT, active INTEGER NOT NULL DEFAULT 1, updated_by TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS ft_filings(
  id INTEGER PRIMARY KEY, label TEXT, admission_id INTEGER, action TEXT, admission_number TEXT, status TEXT NOT NULL DEFAULT 'draft',
  data TEXT NOT NULL, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, exported_at TEXT);
CREATE TABLE IF NOT EXISTS ft_exports(
  id INTEGER PRIMARY KEY, filing_id INTEGER NOT NULL REFERENCES ft_filings(id), ts TEXT, user TEXT, mode TEXT, eol TEXT,
  line_count INTEGER, sha256 TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS ft_responses(
  id INTEGER PRIMARY KEY, filing_id INTEGER NOT NULL REFERENCES ft_filings(id), ts TEXT, user TEXT, admission_number TEXT, disposition TEXT,
  message_type TEXT, message_code TEXT, outcome TEXT, summary TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS ft_outbox(
  id INTEGER PRIMARY KEY, filing_id INTEGER NOT NULL REFERENCES ft_filings(id), env TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, batch_ref TEXT, idempotency_key TEXT NOT NULL UNIQUE, sha256 TEXT NOT NULL,
  line_count INTEGER, last_error TEXT, leased_by TEXT, leased_until TEXT, created_by TEXT, created_at TEXT, approved_by TEXT, approved_at TEXT,
  sent_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS ft_outbox_filing ON ft_outbox(filing_id);
CREATE TABLE IF NOT EXISTS ft_transmissions(
  id INTEGER PRIMARY KEY, outbox_id INTEGER NOT NULL REFERENCES ft_outbox(id), ts TEXT, direction TEXT NOT NULL, transport TEXT, sha256 TEXT,
  size INTEGER, body TEXT);
CREATE TABLE IF NOT EXISTS documents(
  id INTEGER PRIMARY KEY, entity TEXT NOT NULL, entity_id INTEGER NOT NULL, kind TEXT, filename TEXT NOT NULL, content_type TEXT NOT NULL,
  size INTEGER NOT NULL, sha256 TEXT NOT NULL, content BLOB NOT NULL, note TEXT, uploaded_by TEXT, uploaded_at TEXT,
  voided_at TEXT, voided_by TEXT, void_reason TEXT);
CREATE INDEX IF NOT EXISTS documents_entity ON documents(entity, entity_id);
CREATE TABLE IF NOT EXISTS invoice_profile(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS invoices(
  id INTEGER PRIMARY KEY, inv_no TEXT UNIQUE, status TEXT NOT NULL DEFAULT 'draft', customer_id INTEGER,
  bill_to_name TEXT NOT NULL, bill_to_address TEXT, bill_to_email TEXT, ship_to_address TEXT, customer_ref TEXT,
  invoice_date TEXT NOT NULL, due_date TEXT, terms TEXT, currency TEXT NOT NULL DEFAULT 'USD',
  seller_name TEXT, seller_address TEXT, seller_contact TEXT, seller_tax_id TEXT, payment_info TEXT, notes TEXT,
  subtotal REAL, discount REAL, shipping REAL, tax_rate REAL, tax REAL, total REAL,
  amount_paid REAL NOT NULL DEFAULT 0, paid_date TEXT, payment_ref TEXT, void_reason TEXT, voided_at TEXT,
  created_by TEXT, created_at TEXT, issued_at TEXT, issued_by TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS invoice_lines(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id), line_no INTEGER, lot_id INTEGER, part_no TEXT,
  description TEXT NOT NULL, qty REAL NOT NULL, uom TEXT, unit_price REAL NOT NULL, amount REAL NOT NULL);
CREATE INDEX IF NOT EXISTS invoice_lines_invoice ON invoice_lines(invoice_id);
CREATE INDEX IF NOT EXISTS invoices_status ON invoices(status, due_date);
CREATE TABLE IF NOT EXISTS recon_runs(
  id INTEGER PRIMARY KEY, run_at TEXT, kind TEXT, run_by TEXT, issues INTEGER, summary TEXT);
"""


# ------------------------------------------------------------------------------------------------ multi-tenancy
# Platform (control) database: the clients, their user accounts, sessions, plans and subscription status.
# Tenant database: one per client (a file on SQLite, a schema on PostgreSQL) with all of that client's business records.
CONTROL_TABLES = ("users", "sessions", "reset_tokens")
TENANT_SCHEMA = re.sub(r"CREATE TABLE IF NOT EXISTS (?:users|sessions|reset_tokens)\(.*?\);\n", "", SCHEMA, flags=re.S)
CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS orgs(
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE COLLATE NOCASE NOT NULL, name TEXT NOT NULL, plan TEXT NOT NULL DEFAULT 'starter',
  status TEXT NOT NULL DEFAULT 'trial', seats INTEGER, trial_ends TEXT, period_end TEXT, store TEXT NOT NULL, notes TEXT,
  created_at TEXT, created_by TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, org_id INTEGER REFERENCES orgs(id), username TEXT NOT NULL COLLATE NOCASE, email TEXT COLLATE NOCASE,
  password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', is_demo INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT, last_login TEXT,
  mfa_secret TEXT, mfa_enabled INTEGER NOT NULL DEFAULT 0, mfa_recovery TEXT, mfa_last_step INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS users_org_name ON users(org_id, username);
CREATE UNIQUE INDEX IF NOT EXISTS users_platform_name ON users(username) WHERE org_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email) WHERE email IS NOT NULL;
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
  created_at TEXT, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reset_tokens(
  id INTEGER PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
  created_at TEXT, expires_at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, ts TEXT, user TEXT, action TEXT, entity TEXT, entity_id TEXT, detail TEXT, org_id INTEGER, prev_hash TEXT, hash TEXT);
"""
CONTROL_TRIGGERS = """
DROP TRIGGER IF EXISTS audit_no_update;
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
DROP TRIGGER IF EXISTS audit_no_delete;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
"""


def use_pg():
    """True when DATABASE_URL (Supabase / Postgres) is configured; otherwise the SQLite file is used."""
    return pgcompat.enabled()


INTEGRITY_ERRORS = (sqlite3.IntegrityError,) + pgcompat.integrity_errors()


def error_text(ex):
    return pgcompat.message_of(ex) if not isinstance(ex, sqlite3.Error) else str(ex)


def where():
    """Human-readable location for the start-up banner (never includes a password)."""
    if pgcompat.database_url():
        return "PostgreSQL " + pgcompat.describe(pgcompat.database_url())
    return db_path()


def db_path():
    return os.environ.get("FTZ_DB", os.path.join(os.getcwd(), "ftz.db"))


def connect(path=None):
    if use_pg():
        return pgcompat.connect(path)
    if path and path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    con = sqlite3.connect(path or db_path(), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def platform_path():
    return os.environ.get("FTZ_PLATFORM_DB") or os.path.join(os.path.dirname(os.path.abspath(db_path())), "platform.db")


def tenant_dir():
    return os.environ.get("FTZ_TENANT_DIR") or os.path.join(os.path.dirname(os.path.abspath(db_path())), "tenants")


def connect_platform():
    """The platform database: clients, user accounts, sessions."""
    if use_pg():
        return pgcompat.connect_schema("platform", test_key=platform_path())
    return connect(platform_path())


def tenant_target(store):
    """Where a client's data lives. '@default' is the original single database (the first client)."""
    if store == "@default":
        return "public" if use_pg() else db_path()
    return store if use_pg() else os.path.join(tenant_dir(), store)


def connect_tenant(org):
    """Open one client's database. Nothing from any other client is reachable through this connection."""
    store = org["store"]
    if use_pg():
        return pgcompat.connect_schema(tenant_target(store), test_key=tenant_target(store) if store != "@default" else db_path())
    return connect(tenant_target(store))


# Columns added after the first release: applied to old databases and new ones alike.
NEW_COLUMNS = [
    ("admission_lines", "part_no", "TEXT"), ("admission_lines", "qty2", "REAL"), ("admission_lines", "uom2", "TEXT"),
    ("admission_lines", "pga_ref", "TEXT"),
    ("lots", "part_no", "TEXT"), ("lots", "received_on", "TEXT"), ("lots", "uom2", "TEXT"),
    ("lots", "qty2_admitted", "REAL"), ("lots", "qty2_on_hand", "REAL"), ("lots", "qty2_out", "REAL"),
    ("movements", "qty2", "REAL"), ("movements", "prev_hash", "TEXT"), ("movements", "hash", "TEXT"),
    ("audit", "prev_hash", "TEXT"), ("audit", "hash", "TEXT"),
    ("activities", "qty2", "REAL"),
    ("inbond_lines", "qty2", "REAL"), ("inbond_lines", "part_no", "TEXT"),
    ("zones", "firms", "TEXT"), ("parts", "mid", "TEXT"), ("ft_filings", "kind", "TEXT DEFAULT 'FT'"),
    ("users", "org_id", "INTEGER"), ("users", "mfa_secret", "TEXT"), ("users", "mfa_enabled", "INTEGER NOT NULL DEFAULT 0"), ("users", "mfa_recovery", "TEXT"), ("users", "mfa_last_step", "INTEGER NOT NULL DEFAULT 0"),
]

# Database-level safeguards: they hold even if application code has a bug.
TRIGGERS = """
DROP TRIGGER IF EXISTS lots_no_negative;
CREATE TRIGGER lots_no_negative BEFORE UPDATE ON lots
WHEN NEW.qty_on_hand < -0.00005 OR NEW.qty_out < -0.00005 OR COALESCE(NEW.qty2_on_hand,0) < -0.00005 OR COALESCE(NEW.qty2_out,0) < -0.00005
BEGIN SELECT RAISE(ABORT, 'negative inventory blocked: this would remove stock that is not in the zone'); END;
DROP TRIGGER IF EXISTS lots_no_negative_ins;
CREATE TRIGGER lots_no_negative_ins BEFORE INSERT ON lots
WHEN NEW.qty_on_hand < 0 OR NEW.qty_out < 0
BEGIN SELECT RAISE(ABORT, 'negative inventory blocked'); END;
DROP TRIGGER IF EXISTS audit_no_update;
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
DROP TRIGGER IF EXISTS audit_no_delete;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
DROP TRIGGER IF EXISTS documents_no_delete;
CREATE TRIGGER documents_no_delete BEFORE DELETE ON documents BEGIN SELECT RAISE(ABORT, 'documents are kept as records: void them instead of deleting'); END;
DROP TRIGGER IF EXISTS documents_no_edit;
CREATE TRIGGER documents_no_edit BEFORE UPDATE ON documents
WHEN NEW.content<>OLD.content OR NEW.sha256<>OLD.sha256 OR NEW.filename<>OLD.filename OR NEW.size<>OLD.size OR NEW.entity<>OLD.entity OR NEW.entity_id<>OLD.entity_id
  OR NEW.uploaded_by<>OLD.uploaded_by OR OLD.voided_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a stored document cannot be changed: void it and upload the corrected file'); END;
DROP TRIGGER IF EXISTS movements_no_update;
CREATE TRIGGER movements_no_update BEFORE UPDATE ON movements BEGIN SELECT RAISE(ABORT, 'the inventory ledger is append-only'); END;
DROP TRIGGER IF EXISTS movements_no_delete;
CREATE TRIGGER movements_no_delete BEFORE DELETE ON movements BEGIN SELECT RAISE(ABORT, 'the inventory ledger is append-only'); END;
"""


_INV_CHANGED = " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in pgcompat.INVOICE_LOCKED)
TRIGGERS += f"""
DROP TRIGGER IF EXISTS invoices_guard;
CREATE TRIGGER invoices_guard BEFORE UPDATE ON invoices
WHEN OLD.status<>'draft' AND (NEW.status='draft' OR {_INV_CHANGED}
  OR (OLD.status IN ('paid','void') AND (NEW.status IS NOT OLD.status OR NEW.amount_paid IS NOT OLD.amount_paid)))
BEGIN SELECT RAISE(ABORT, '{pgcompat.INVOICE_MSG}'); END;
DROP TRIGGER IF EXISTS invoices_no_delete;
CREATE TRIGGER invoices_no_delete BEFORE DELETE ON invoices WHEN OLD.status<>'draft'
BEGIN SELECT RAISE(ABORT, 'issued invoices are kept as records: void them instead of deleting'); END;
DROP TRIGGER IF EXISTS invoice_lines_no_insert;
CREATE TRIGGER invoice_lines_no_insert BEFORE INSERT ON invoice_lines WHEN (SELECT status FROM invoices WHERE id=NEW.invoice_id)<>'draft'
BEGIN SELECT RAISE(ABORT, 'the lines of an issued invoice cannot be changed'); END;
DROP TRIGGER IF EXISTS invoice_lines_no_update;
CREATE TRIGGER invoice_lines_no_update BEFORE UPDATE ON invoice_lines WHEN (SELECT status FROM invoices WHERE id=OLD.invoice_id)<>'draft'
BEGIN SELECT RAISE(ABORT, 'the lines of an issued invoice cannot be changed'); END;
DROP TRIGGER IF EXISTS invoice_lines_no_delete;
CREATE TRIGGER invoice_lines_no_delete BEFORE DELETE ON invoice_lines WHEN (SELECT status FROM invoices WHERE id=OLD.invoice_id)<>'draft'
BEGIN SELECT RAISE(ABORT, 'the lines of an issued invoice cannot be changed'); END;
"""


def _migrate(con, new_columns=None, schema=None):
    if use_pg():
        return _migrate_pg(con, schema or SCHEMA, NEW_COLUMNS if new_columns is None else new_columns)
    for table, col, decl in (NEW_COLUMNS if new_columns is None else new_columns):
        if col not in [r[1] for r in con.execute(f"PRAGMA table_info({table})")]:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    # Lots created before receipt dates existed: use the admission date (or creation day).
    con.execute("""UPDATE lots SET received_on=COALESCE((SELECT entry_date FROM admissions a WHERE a.id=lots.admission_id),
                   substr(created_at,1,10)) WHERE received_on IS NULL""")
    con.executescript(TRIGGERS)


def _migrate_pg(con, schema=None, new_columns=None, tenant=True):
    """Postgres: build the schema from the SQLite one. FTZ_SKIP_DDL=1 leaves it alone (the app role then needs no DDL rights)."""
    if os.environ.get("FTZ_SKIP_DDL") == "1":
        return
    has_ext = con.execute("SELECT 1 FROM pg_namespace WHERE nspname='extensions'").fetchone()
    con.executescript("CREATE EXTENSION IF NOT EXISTS citext" + (" WITH SCHEMA extensions" if has_ext else ""))
    con.executescript(pgcompat.schema_sql(schema or SCHEMA, NEW_COLUMNS if new_columns is None else new_columns, tenant=tenant))
    if tenant:
        con.execute("""UPDATE lots SET received_on=COALESCE((SELECT entry_date FROM admissions a WHERE a.id=lots.admission_id),
                       substr(created_at,1,10)) WHERE received_on IS NULL""")


def init_tenant(con):
    """Create (or bring up to date) one client's database: business tables only, no user accounts."""
    cols = [c for c in NEW_COLUMNS if c[0] not in CONTROL_TABLES]
    if use_pg():
        _migrate_pg(con, TENANT_SCHEMA, cols)
    else:
        con.executescript(TENANT_SCHEMA)
        _migrate(con, cols)
    for k, v in DEFAULT_SETTINGS.items():
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    con.commit()


def init_control(con):
    """Create (or bring up to date) the platform database."""
    if use_pg():
        _migrate_pg(con, CONTROL_SCHEMA, [], tenant=False)
    else:
        con.executescript(CONTROL_SCHEMA)
        con.executescript(CONTROL_TRIGGERS)
    con.commit()


def init(con):
    if use_pg():
        _migrate(con)
        for k, v in DEFAULT_SETTINGS.items():
            con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        con.commit()
        return
    con.executescript(SCHEMA)
    _migrate(con)
    for k, v in DEFAULT_SETTINGS.items():
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    con.commit()


def dump_all(con):
    """Every table as plain rows (Postgres mode backup download)."""
    names = [r[0] for r in con.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema() ORDER BY 1").fetchall()]
    return {t: rows(con, f"SELECT * FROM {t}") for t in names if t not in CONTROL_TABLES}    # user accounts live in the platform database


def now():
    return datetime.now().isoformat(timespec="seconds")


def rows(con, sql, args=()):
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def one(con, sql, args=()):
    r = con.execute(sql, args).fetchone()
    return dict(r) if r else None


def next_no(con, prefix, year):
    """Sequential document number such as e214-2026-0001."""
    name = f"{prefix}-{year}"
    con.execute("INSERT OR IGNORE INTO counters(name,n) VALUES(?,0)", (name,))
    con.execute("UPDATE counters SET n=n+1 WHERE name=?", (name,))
    n = con.execute("SELECT n FROM counters WHERE name=?", (name,)).fetchone()[0]
    return f"{prefix}-{year}-{n:04d}"


def _norm(v):
    if isinstance(v, bool) or v is None:
        return "" if v is None else str(v)
    if isinstance(v, (int, float)):
        return repr(float(v))
    return str(v)


def chain_hash(prev, *parts):
    """SHA-256 over the previous row's hash and this row's fields: editing any earlier row breaks every later hash."""
    return hashlib.sha256((prev + "\x1f" + "\x1f".join(_norm(p) for p in parts)).encode()).hexdigest()


def last_hash(con, table):
    r = con.execute(f"SELECT hash FROM {table} WHERE hash IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    return r[0] if r else ""


AUDIT_FIELDS = ("ts", "user", "action", "entity", "entity_id", "detail")
MOVE_FIELDS = ("ts", "lot_id", "kind", "qty", "qty2", "value", "ref_type", "ref_no", "note", "user", "duty")


def audit(con, user, action, entity, entity_id, detail=None, org_id=None):
    """Append to the hash-chained audit log. org_id is recorded only in the platform database, to tell clients' account events apart."""
    ts, user = now(), user or "unknown"
    detail = json.dumps(detail, default=str) if detail is not None else None
    prev = last_hash(con, "audit")
    h = chain_hash(prev, ts, user, action, entity, str(entity_id), detail)
    if org_id is not None:
        con.execute("INSERT INTO audit(ts,user,action,entity,entity_id,detail,org_id,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
                    (ts, user, action, entity, str(entity_id), detail, org_id, prev, h))
        return
    con.execute("INSERT INTO audit(ts,user,action,entity,entity_id,detail,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
                (ts, user, action, entity, str(entity_id), detail, prev, h))
