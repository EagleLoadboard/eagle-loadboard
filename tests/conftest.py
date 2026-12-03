import os
import tempfile
from datetime import timedelta

_TMP = tempfile.mkdtemp(prefix="eagle-test-")
os.environ["EAGLE_DB"] = os.path.join(_TMP, "web.db")        # must be set before importing app.*
os.environ["EAGLE_DISABLE_POLLER"] = "1"
os.environ["BOARD_MODE"] = "full_ops"                           # legacy suites run full ops; test_listing.py flips it
os.environ["SEED_DEMO"] = "1"
os.environ.pop("APP_ENV", None)
os.environ["EAGLE_LLM_DISABLE"] = "1"
os.environ["EAGLE_ONLINE"] = "0"                                 # tests never touch the network
os.environ["EAGLE_UPLOAD_DIR"] = os.path.join(_TMP, "uploads")

import pytest  # noqa: E402

from app import db, seed, workflow as wf  # noqa: E402


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(str(tmp_path / "t.db"))
    db.init_db(c)
    seed.seed(c, with_loads=False)
    yield c
    c.close()


@pytest.fixture()
def shipper(conn):
    return db.row(conn, "SELECT * FROM users WHERE role='shipper' ORDER BY id LIMIT 1")


def make_load(conn, shipper, origin="Colorado Springs, CO", dest="Denver, CO", eq="gooseneck_40", weight=9000, **kw):
    base = wf.now() + timedelta(days=1)
    f = {"origin": origin, "destination": dest, "equipment_type": eq, "commodity": "Test cargo", "weight_lbs": str(weight),
         "length_ft": str(kw.get("length", 20)), "width_ft": str(kw.get("width", "")), "height_ft": str(kw.get("height", "")),
         "pickup_start": base.replace(hour=8, minute=0).strftime("%Y-%m-%dT%H:%M"),
         "pickup_end": base.replace(hour=12, minute=0).strftime("%Y-%m-%dT%H:%M"),
         "delivery_start": (base + timedelta(days=kw.get("days", 1))).replace(hour=8, minute=0).strftime("%Y-%m-%dT%H:%M"),
         "delivery_end": (base + timedelta(days=kw.get("days", 1))).replace(hour=20, minute=0).strftime("%Y-%m-%dT%H:%M")}
    if kw.get("hazmat"):
        f["hazmat"] = "1"
    return wf.create_load(conn, shipper["shipper_id"], shipper["id"], f"shipper:{shipper['email']}", wf.parse_load_form(f))


def png_bytes(text="FAKE", size=(200, 120)):
    import io
    from PIL import Image, ImageDraw
    im = Image.new("RGB", size, "white")
    ImageDraw.Draw(im).text((10, 10), text, fill="black")
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def pdf_bytes():
    import io
    from reportlab.pdfgen import canvas
    b = io.BytesIO()
    c = canvas.Canvas(b)
    c.drawString(72, 720, "FAKE POD")
    c.save()
    return b.getvalue()


def dispatched_load(conn, shipper, **kw):
    """A load taken all the way to DISPATCHED on truck-1 (approving anything that needs Jeremy along the way)."""
    from app import db, workflow as wf
    lid = make_load(conn, shipper, **kw)
    for r in db.rows(conn, "SELECT id FROM approval_requests WHERE status='PENDING'"):
        wf.decide_approval(conn, r["id"], True, "staff:jeremy")
    wf.accept_quote(conn, db.row(conn, "SELECT id FROM quotes WHERE load_id=? AND status='OFFERED'", (lid,))["id"], "shipper:x")
    for r in db.rows(conn, "SELECT id FROM approval_requests WHERE status='PENDING'"):
        wf.decide_approval(conn, r["id"], True, "staff:jeremy")
    t1 = db.row(conn, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"]
    wf.assign_load(conn, lid, t1)
    for r in db.rows(conn, "SELECT id FROM approval_requests WHERE status='PENDING'"):
        wf.decide_approval(conn, r["id"], True, "staff:jeremy")
    return lid


@pytest.fixture()
def fresh_client(tmp_path, monkeypatch):
    """A TestClient on its own freshly seeded DB + upload dir (so tests can mutate freely)."""
    from fastapi.testclient import TestClient
    from app import config
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "web.db"))
    monkeypatch.setenv("EAGLE_UPLOAD_DIR", str(tmp_path / "uploads"))
    from app.main import app
    with TestClient(app) as c:
        yield c


def login(client, email, pw="demo1234"):
    client.post("/logout")
    r = client.post("/login", data={"email": email, "password": pw}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"]
