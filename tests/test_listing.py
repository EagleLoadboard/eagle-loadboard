"""BOARD_MODE=listing_only: Eagle as a direct load-listing board (no broker authority).

Covers shipper sign-up/posting, carrier sign-up, carriers seeing direct shipper contact, and that every broker /
quote / rate-con / dispatch / invoice / payment route is gated off in this mode."""
import os
import subprocess
import sys
from datetime import date, timedelta

import pytest

from app import config, db
from tests.conftest import login

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOTICE = "Eagle is a direct load-listing board only, not a freight broker. Shippers and carriers contract and settle directly."


def _client(tmp_path, monkeypatch, mode="listing_only", seed_demo=True):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(config, "BOARD_MODE", mode)
    monkeypatch.setattr(config, "SEED_DEMO", seed_demo)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "listing.db"))
    monkeypatch.setenv("EAGLE_UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.delenv("EAGLE_EMAIL_PROVIDER", raising=False)
    from app.main import app
    return TestClient(app)


@pytest.fixture()
def lc(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        yield c


def _db():
    return db.connect(config.DB_PATH)


def _count(sql, args=()):
    c = _db()
    try:
        return c.execute(sql, args).fetchone()[0]
    finally:
        c.close()


def signup_shipper(c, email="newshipper@example.test", phone="719-555-0199"):
    c.post("/logout")
    r = c.post("/signup", data={"company": "Real Test Fab LLC", "name": "Terry Tester", "email": email, "phone": phone,
                                "password": "longpassword1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/shipper/listings/new", r.text
    return r


def load_form(**kw):
    d = date.today() + timedelta(days=2)
    f = {"origin": "Colorado Springs, CO", "destination": "Grand Junction, CO", "equipment_type": "gooseneck_40",
         "pickup_date": d.isoformat(), "delivery_date": (d + timedelta(days=1)).isoformat(), "commodity": "Steel beams",
         "weight_lbs": "10400", "length_ft": "36", "target_rate": "1450", "rate_basis": "flat",
         "contact_name": "Terry Tester", "contact_phone": "719-555-0199", "contact_email": "terry.direct@example.test"}
    f.update(kw)
    return f


def signup_carrier(c, email="carrier.new@example.test", **kw):
    c.post("/logout")
    data = {"company": "Peak Hotshot LLC", "usdot": "3456789", "mc": "MC-123456", "equipment": ["hotshot_flatbed", "gooseneck_40"],
            "home_base": "Falcon, CO", "contact_name": "Casey Carrier", "phone": "719-555-0123", "email": email, "password": "longpassword2"}
    data.update(kw)
    return c.post("/carrier/signup", data=data, follow_redirects=False)


# ---------------------------------------------------------------- landing
def test_landing_states_niche_and_non_broker_notice(lc):
    r = lc.get("/")
    assert r.status_code == 200
    t = r.text
    for s in ("Hotshot flatbed", "Gooseneck flatbed up to 40 ft", "Partial flatbed", "Step deck"):
        assert s in t
    assert NOTICE in t
    assert "Not a freight broker" in t
    assert "instant quote" not in t.lower()            # full-ops pitch is gone


def test_landing_teaser_never_shows_shipper_contact(lc):
    t = lc.get("/").text
    assert "Colorado Springs, CO" in t                  # demo lane teaser
    assert "@acme-fake.example.test" not in t.split("Local demo logins")[0]   # no shipper email in the lane list
    assert "+1-555-0142" not in t


def test_production_landing_hides_demo_logins(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, seed_demo=False) as c:
        t = c.get("/").text
        assert "demo1234" not in t and "Local demo logins" not in t
        assert "No open loads right now" in t
        assert _count("SELECT COUNT(*) FROM users") == 0


def test_footer_notice_on_every_page(lc):
    for p in ("/signup", "/carrier/signup", "/login", "/terms"):
        assert NOTICE in lc.get(p).text, p


# ---------------------------------------------------------------- shipper
def test_shipper_signup_and_post_load_with_direct_contact(lc):
    signup_shipper(lc)
    assert "Your direct contact" in lc.get("/shipper/listings/new").text
    r = lc.post("/shipper/listings/new", data=load_form(), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/shipper/listings"
    page = lc.get("/shipper/listings").text
    assert "Colorado Springs, CO" in page and "Grand Junction, CO" in page and "$1,450.00" in page
    L = db.row(_db(), "SELECT * FROM listings WHERE origin='Colorado Springs, CO' AND destination='Grand Junction, CO'")
    assert L["contact_phone"] == "719-555-0199" and L["contact_email"] == "terry.direct@example.test"
    assert L["target_rate_cents"] == 145000 and L["status"] == "OPEN"
    # a confirmation went to the LOCAL outbox only
    assert _count("SELECT COUNT(*) FROM outbox WHERE event='listing_posted' AND provider='outbox'") == 1


def test_posting_creates_no_quote_ratecon_invoice_or_approval(lc):
    before = {t: _count(f"SELECT COUNT(*) FROM {t}") for t in ("loads", "quotes", "tenders", "rate_cons", "invoices", "payments",
                                                                  "approval_requests", "assignments")}
    signup_shipper(lc)
    lc.post("/shipper/listings/new", data=load_form())
    lc.post("/shipper/listings/new", data=load_form(target_rate="", destination="Moab, UT"))
    after = {t: _count(f"SELECT COUNT(*) FROM {t}") for t in before}
    assert before == after


def test_target_rate_is_optional(lc):
    signup_shipper(lc)
    r = lc.post("/shipper/listings/new", data=load_form(target_rate=""), follow_redirects=False)
    assert r.status_code == 303
    assert db.row(_db(), "SELECT target_rate_cents FROM listings ORDER BY id DESC LIMIT 1")["target_rate_cents"] is None


@pytest.mark.parametrize("override,msg", [
    ({"equipment_type": "other"}, "only move hotshot and partial flatbed"),
    ({"equipment_type": "dry_van_53"}, "only move hotshot and partial flatbed"),
    ({"equipment_type": "step_deck", "weight_lbs": "30000"}, "hotshot-weight freight only"),
    ({"equipment_type": "gooseneck_40", "length_ft": "45"}, "up to 40 ft"),
    ({"contact_phone": "555"}, "direct phone number"),
    ({"contact_email": "nope"}, "valid email"),
])
def test_listing_validation(lc, override, msg):
    signup_shipper(lc)
    r = lc.post("/shipper/listings/new", data=load_form(**override))
    assert r.status_code == 400 and msg in r.text


def test_shipper_signup_requires_phone_and_strong_password(lc):
    r = lc.post("/signup", data={"company": "X", "name": "Y", "email": "x@example.test", "phone": "", "password": "longpassword"})
    assert r.status_code == 400 and "phone" in r.text
    r = lc.post("/signup", data={"company": "X", "name": "Y", "email": "x@example.test", "phone": "7195550100", "password": "short"})
    assert r.status_code == 400 and "8 characters" in r.text


def test_shipper_marks_covered_and_it_leaves_the_board(lc):
    signup_shipper(lc)
    lc.post("/shipper/listings/new", data=load_form(destination="Durango, CO"))
    lid = db.row(_db(), "SELECT id FROM listings WHERE destination='Durango, CO'")["id"]
    assert lc.post(f"/shipper/listings/{lid}/status", data={"status": "COVERED"}, follow_redirects=False).status_code == 303
    assert signup_carrier(lc).status_code == 303
    assert "Durango, CO" not in lc.get("/board").text
    assert lc.get(f"/board/{lid}").status_code == 404


def test_shipper_cannot_change_someone_elses_listing(lc):
    login(lc, "dispatch@acme-fake.example.test")
    other = db.row(_db(), "SELECT l.id FROM listings l JOIN users u ON u.id=l.shipper_user_id WHERE u.email<>?",
                   ("dispatch@acme-fake.example.test",))["id"]
    assert lc.post(f"/shipper/listings/{other}/status", data={"status": "CLOSED"}).status_code == 404


# ---------------------------------------------------------------- carrier
def test_carrier_signup_and_sees_direct_shipper_contact(lc):
    signup_shipper(lc)
    lc.post("/shipper/listings/new", data=load_form(destination="Pueblo West, CO"))
    r = signup_carrier(lc)
    assert r.status_code == 303 and r.headers["location"] == "/board"
    p = db.row(_db(), "SELECT * FROM carrier_profiles WHERE email='carrier.new@example.test'")
    assert p["usdot"] == "3456789" and p["mc"] == "123456" and p["home_base"] == "Falcon, CO" and "gooseneck_40" in p["equipment_json"]
    board = lc.get("/board").text
    assert "Pueblo West, CO" in board
    assert 'href="tel:719-555-0199"' in board and "mailto:terry.direct@example.test" in board
    assert "Peak Hotshot LLC" in board and NOTICE in board
    lid = db.row(_db(), "SELECT id FROM listings WHERE destination='Pueblo West, CO'")["id"]
    d = lc.get(f"/board/{lid}")
    assert d.status_code == 200 and "Call 719-555-0199" in d.text
    assert _count("SELECT COUNT(*) FROM listing_contact_views WHERE listing_id=?", (lid,)) == 1


@pytest.mark.parametrize("override,msg", [
    ({"usdot": ""}, "USDOT number is required"),
    ({"usdot": "123456789012"}, "USDOT number is required"),
    ({"equipment": ["dry_van_53"]}, "Pick at least one equipment type"),
    ({"home_base": ""}, "home base are required"),
])
def test_carrier_signup_validation(lc, override, msg):
    r = signup_carrier(lc, **override)
    assert r.status_code == 400 and msg in r.text


def test_carrier_login_lands_on_board_and_filters(lc):
    loc = login(lc, "carrier1@hotshot-fake.example.test")
    assert loc == "/board"
    t = lc.get("/board?equipment=partial_flatbed").text
    assert "Cheyenne, WY" in t and "Midland, TX" not in t
    assert "Midland, TX" in lc.get("/board?destination=midland").text


def test_board_contact_hidden_from_public_and_shippers(lc):
    lc.post("/logout")
    r = lc.get("/board", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    login(lc, "dispatch@acme-fake.example.test")
    assert lc.get("/board").status_code == 403


def test_suspended_carrier_loses_board_access(lc):
    login(lc, "jeremy@eagle.local")
    pid = db.row(_db(), "SELECT id FROM carrier_profiles WHERE email='carrier1@hotshot-fake.example.test'")["id"]
    assert lc.post(f"/staff/listings/carriers/{pid}/status", data={"status": "SUSPENDED"}, follow_redirects=False).status_code == 303
    login(lc, "carrier1@hotshot-fake.example.test")
    assert lc.get("/board").status_code == 403


def test_staff_admin_moderation(lc):
    login(lc, "jeremy@eagle.local")
    assert lc.get("/staff", follow_redirects=False).headers["location"] == "/staff/listings"
    t = lc.get("/staff/listings").text
    assert "Board admin" in t and "Fake Front Range Hotshot LLC" in t
    lid = db.row(_db(), "SELECT id FROM listings WHERE status='OPEN' LIMIT 1")["id"]
    lc.post(f"/staff/listings/{lid}/status", data={"status": "CLOSED"})
    assert db.row(_db(), "SELECT status FROM listings WHERE id=?", (lid,))["status"] == "CLOSED"
    assert lc.get("/board").status_code == 200        # staff can view the board too


# ---------------------------------------------------------------- gating
GATED = [("GET", "/shipper/loads/new"), ("POST", "/shipper/loads/new"), ("GET", "/shipper/loads/1"),
         ("POST", "/shipper/quotes/1/accept"), ("POST", "/shipper/quotes/1/decline"), ("POST", "/shipper/loads/1/requote"),
         ("GET", "/shipper/ratecons/1.pdf"), ("GET", "/staff/ratecons/1.html"), ("GET", "/staff/approvals"),
         ("POST", "/staff/approvals/1/approve"), ("GET", "/staff/loads"), ("GET", "/staff/loads/1"), ("POST", "/staff/loads/1/advance"),
         ("GET", "/staff/dispatch"), ("POST", "/staff/dispatch/assign"), ("POST", "/staff/assignments/1/ack"),
         ("GET", "/staff/payments"), ("POST", "/staff/payments"), ("GET", "/staff/rates"), ("POST", "/staff/rates"),
         ("POST", "/staff/mode"), ("POST", "/staff/settings/bt-authority"), ("GET", "/staff/fleet"), ("POST", "/staff/eld/poll"),
         ("POST", "/staff/policy"), ("GET", "/files/1"), ("POST", "/staff/loads/1/documents"), ("GET", "/driver"), ("POST", "/driver/status")]


@pytest.mark.parametrize("method,path", GATED)
def test_broker_and_invoice_routes_gated_even_for_staff(lc, method, path):
    login(lc, "jeremy@eagle.local")
    r = lc.request(method, path, follow_redirects=False)
    assert r.status_code == 404, (method, path, r.status_code)
    assert "not a freight broker" in r.text


def test_shipper_home_redirects_to_listings(lc):
    login(lc, "dispatch@acme-fake.example.test")
    r = lc.get("/shipper", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/shipper/listings"


def test_listing_routes_gated_in_full_ops(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, mode="full_ops") as c:
        for p in ("/board", "/carrier/signup", "/shipper/listings", "/staff/listings"):
            assert c.get(p, follow_redirects=False).status_code == 404, p
        login(c, "jeremy@eagle.local")
        assert c.get("/staff/dispatch").status_code == 200       # full ops still intact
        assert "instant quote" in c.get("/signup").text.lower() or "quotes are instant" in c.get("/signup").text.lower()


# ---------------------------------------------------------------- deployment readiness
def test_healthz(lc):
    r = lc.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok", "board_mode": "listing_only", "db": "ok"}
    assert lc.get("/api/health").json()["board_mode"] == "listing_only"
    assert lc.get("/docs").status_code == 404                     # no public API explorer


def test_security_headers(lc):
    r = lc.get("/")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"


def test_admin_bootstrap_without_demo(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_EMAIL", "owner@example.test")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "a-long-admin-password")
    with _client(tmp_path, monkeypatch, seed_demo=False) as c:
        assert login(c, "owner@example.test", "a-long-admin-password") == "/staff/listings"
        assert _count("SELECT COUNT(*) FROM users") == 1


def _py(code, **env):
    e = {k: v for k, v in os.environ.items() if k not in ("EAGLE_DB", "APP_ENV", "SESSION_SECRET", "EAGLE_SECRET", "DATABASE_URL", "BOARD_MODE", "SEED_DEMO")}
    e.update(env)
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=e, capture_output=True, text=True)


def test_config_defaults_to_listing_only_and_parses_database_url():
    r = _py("from app import config; print(config.BOARD_MODE, config.DB_PATH)", DATABASE_URL="sqlite:////var/data/eagle.db")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["listing_only", "/var/data/eagle.db"]


def test_config_production_guards():
    r = _py("import app.config", APP_ENV="production")
    assert r.returncode != 0 and "SESSION_SECRET" in r.stderr
    r = _py("from app import config; print(config.SEED_DEMO, config.SECURE_COOKIES)", APP_ENV="production",
            SESSION_SECRET="x" * 40, PUBLIC_BASE_URL="https://example.com")
    assert r.returncode == 0 and r.stdout.split() == ["False", "True"], r.stderr
    assert _py("import app.config", BOARD_MODE="broker").returncode != 0
    assert _py("import app.config", DATABASE_URL="postgres://x/y").returncode != 0
