import json
import sqlite3
import threading
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
  pw_hash TEXT NOT NULL, shipper_id INTEGER, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shippers(
  id INTEGER PRIMARY KEY, legal_name TEXT NOT NULL, dba TEXT, billing_address TEXT,
  payment_terms TEXT DEFAULT 'Net 30', credit_limit_cents INTEGER DEFAULT 0,
  credit_status TEXT DEFAULT 'NEW', w9_on_file INTEGER DEFAULT 0, is_demo INTEGER DEFAULT 0,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS carriers(
  id INTEGER PRIMARY KEY, legal_name TEXT NOT NULL, usdot TEXT, mc TEXT,
  authority_status TEXT, insurance_expiry TEXT, is_self INTEGER DEFAULT 0,
  is_authorized_carrier INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS trucks(
  id INTEGER PRIMARY KEY, unit_no TEXT UNIQUE NOT NULL, description TEXT, carrier_id INTEGER,
  operating_mode TEXT NOT NULL DEFAULT 'LEASED_ON', eld_vehicle_id TEXT, base_city TEXT,
  equipment_json TEXT NOT NULL, deck_length_ft REAL, capacity_lbs INTEGER,
  active INTEGER DEFAULT 1, is_demo INTEGER DEFAULT 0, notes TEXT);
CREATE TABLE IF NOT EXISTS drivers(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, truck_id INTEGER, eld_driver_id TEXT, is_demo INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS loads(
  id INTEGER PRIMARY KEY, load_number TEXT UNIQUE NOT NULL, shipper_id INTEGER NOT NULL, created_by INTEGER,
  origin_city TEXT, origin_lat REAL, origin_lng REAL, dest_city TEXT, dest_lat REAL, dest_lng REAL,
  pickup_start TEXT, pickup_end TEXT, delivery_start TEXT, delivery_end TEXT,
  commodity TEXT, weight_lbs INTEGER, length_ft REAL, width_ft REAL, height_ft REAL,
  equipment_type TEXT, accessorials_json TEXT DEFAULT '{}', hazmat INTEGER DEFAULT 0, notes TEXT,
  status TEXT NOT NULL, operating_mode_at_booking TEXT, carrier_of_record_id INTEGER,
  miles REAL, revenue_cents INTEGER, cost_cents INTEGER, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS load_events(
  id INTEGER PRIMARY KEY, load_id INTEGER NOT NULL, ts TEXT NOT NULL, label TEXT NOT NULL, detail TEXT);
CREATE TABLE IF NOT EXISTS quotes(
  id INTEGER PRIMARY KEY, load_id INTEGER NOT NULL, version INTEGER NOT NULL,
  miles_loaded REAL, miles_deadhead REAL, breakdown_json TEXT, total_cents INTEGER NOT NULL,
  est_cost_cents INTEGER, margin_pct REAL, valid_until TEXT, status TEXT NOT NULL,
  approval_request_id INTEGER, auto_approved INTEGER DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tenders(
  id INTEGER PRIMARY KEY, quote_id INTEGER NOT NULL, load_id INTEGER NOT NULL,
  direction TEXT DEFAULT 'INBOUND_TO_CARRIER', operating_mode TEXT NOT NULL,
  carrier_of_record_id INTEGER NOT NULL, total_cents INTEGER NOT NULL, status TEXT NOT NULL,
  expires_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rate_cons(
  id INTEGER PRIMARY KEY, tender_id INTEGER NOT NULL, load_id INTEGER NOT NULL, rc_number TEXT UNIQUE,
  issuer_carrier_id INTEGER NOT NULL, total_cents INTEGER NOT NULL, status TEXT NOT NULL,
  html TEXT, terms_hash TEXT, warnings_json TEXT DEFAULT '[]',
  approval_request_id INTEGER, auto_approved INTEGER DEFAULT 0, issued_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS assignments(
  id INTEGER PRIMARY KEY, load_id INTEGER NOT NULL, truck_id INTEGER NOT NULL, driver_id INTEGER,
  status TEXT NOT NULL, exposure_cents INTEGER NOT NULL, score REAL, score_json TEXT,
  ai_rationale TEXT, rationale_source TEXT, approval_request_id INTEGER, auto_approved INTEGER DEFAULT 0,
  carrier_ack_required INTEGER DEFAULT 0, carrier_ack_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tracking_pings(
  id INTEGER PRIMARY KEY, truck_id INTEGER NOT NULL, ts TEXT NOT NULL, lat REAL, lng REAL,
  speed REAL, odometer REAL, engine_state TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS hos_status(
  id INTEGER PRIMARY KEY, driver_id INTEGER NOT NULL, ts TEXT NOT NULL, duty_status TEXT,
  drive_rem_h REAL, shift_rem_h REAL, cycle_rem_h REAL, violation INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS eld_mock(
  truck_id INTEGER PRIMARY KEY, lat REAL, lng REAL, city TEXT, drive_rem_h REAL, shift_rem_h REAL,
  cycle_rem_h REAL, duty_status TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS invoices(
  id INTEGER PRIMARY KEY, invoice_no TEXT UNIQUE, kind TEXT NOT NULL, load_id INTEGER NOT NULL,
  issuer_carrier_id INTEGER, bill_to TEXT, total_cents INTEGER NOT NULL, settlement_expected_cents INTEGER,
  status TEXT NOT NULL, approval_request_id INTEGER, auto_approved INTEGER DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY, direction TEXT NOT NULL, invoice_id INTEGER, counterparty TEXT, method TEXT,
  amount_cents INTEGER NOT NULL, memo TEXT, status TEXT NOT NULL, approval_request_id INTEGER,
  auto_approved INTEGER DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approval_policy(
  id INTEGER PRIMARY KEY, scope TEXT NOT NULL, threshold_cents INTEGER NOT NULL, comparator TEXT DEFAULT '>=',
  effective_from TEXT NOT NULL, set_by TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approval_requests(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, subject_type TEXT NOT NULL, subject_id INTEGER NOT NULL,
  amount_cents INTEGER NOT NULL, policy_id INTEGER, policy_threshold_snapshot INTEGER,
  decision_path TEXT NOT NULL, hitl_reasons TEXT, summary TEXT, proposed_by TEXT,
  status TEXT NOT NULL, decided_by TEXT, decided_at TEXT, reason TEXT, expires_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
  subject_type TEXT, subject_id INTEGER, amount_cents INTEGER, policy_decision TEXT,
  auto_approved INTEGER DEFAULT 0, payload_json TEXT, model TEXT, prev_hash TEXT NOT NULL, entry_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents(
  id INTEGER PRIMARY KEY, load_id INTEGER NOT NULL, doc_type TEXT NOT NULL, filename TEXT, stored_name TEXT NOT NULL,
  thumb_name TEXT, mime TEXT, size_bytes INTEGER, sha256 TEXT, uploaded_by TEXT, uploaded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, event TEXT NOT NULL, channel TEXT NOT NULL, provider TEXT NOT NULL,
  to_addr TEXT, to_name TEXT, subject TEXT, body TEXT, load_id INTEGER, status TEXT NOT NULL, detail TEXT);
CREATE TABLE IF NOT EXISTS geocode_cache(
  query TEXT PRIMARY KEY, label TEXT, lat REAL, lng REAL, source TEXT, found INTEGER NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS route_cache(
  key TEXT PRIMARY KEY, miles REAL NOT NULL, source TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dvir_reports(
  id INTEGER PRIMARY KEY, truck_id INTEGER NOT NULL, driver_id INTEGER, load_id INTEGER, kind TEXT NOT NULL,
  items_json TEXT NOT NULL, notes TEXT, defects INTEGER DEFAULT 0, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS carrier_profiles(
  id INTEGER PRIMARY KEY, user_id INTEGER UNIQUE NOT NULL, company TEXT NOT NULL, usdot TEXT NOT NULL, mc TEXT,
  equipment_json TEXT NOT NULL, home_base TEXT NOT NULL, contact_name TEXT NOT NULL, phone TEXT NOT NULL, email TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'ACTIVE', is_demo INTEGER DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS listings(
  id INTEGER PRIMARY KEY, ref TEXT UNIQUE, shipper_user_id INTEGER NOT NULL, company TEXT NOT NULL,
  contact_name TEXT NOT NULL, contact_phone TEXT NOT NULL, contact_email TEXT NOT NULL,
  origin TEXT NOT NULL, destination TEXT NOT NULL, equipment_type TEXT NOT NULL, pickup_date TEXT NOT NULL, delivery_date TEXT,
  commodity TEXT NOT NULL, weight_lbs INTEGER NOT NULL, length_ft REAL, tarp INTEGER DEFAULT 0, hazmat INTEGER DEFAULT 0,
  target_rate_cents INTEGER, rate_basis TEXT, notes TEXT, status TEXT NOT NULL DEFAULT 'OPEN', is_demo INTEGER DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS listing_contact_views(
  id INTEGER PRIMARY KEY, listing_id INTEGER NOT NULL, carrier_user_id INTEGER NOT NULL, ts TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

_init_lock = threading.Lock()


def connect(path: str | None = None) -> sqlite3.Connection:
    c = sqlite3.connect(path or config.DB_PATH, timeout=30, check_same_thread=False, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=OFF")
    return c


MIGRATIONS = [  # (table, column, DDL) added after the first release; applied to older DB files
    ("loads", "driver_status", "TEXT"),
    ("users", "phone", "TEXT"),
    ("users", "driver_id", "INTEGER"),
    ("approval_requests", "expiry_notified", "INTEGER DEFAULT 0"),
]


def init_db(c: sqlite3.Connection):
    with _init_lock:
        c.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:
            cols = [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def get_setting(c, key, default=None):
    r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def set_setting(c, key, value):
    c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (key, json.dumps(value)))


def rows(c, sql, args=()):
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def row(c, sql, args=()):
    r = c.execute(sql, args).fetchone()
    return dict(r) if r else None
