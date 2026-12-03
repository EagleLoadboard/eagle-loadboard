from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import workflow as wf
from app.main import app


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _login(client, email, pw="demo1234"):
    client.post("/logout")
    r = client.post("/login", data={"email": email, "password": pw}, follow_redirects=False)
    assert r.status_code == 303


def _form():
    base = wf.now() + timedelta(days=1)
    f = lambda d, h: (base + timedelta(days=d)).replace(hour=h, minute=0).strftime("%Y-%m-%dT%H:%M")
    return {"origin": "Colorado Springs, CO", "destination": "Denver, CO", "pickup_start": f(0, 8), "pickup_end": f(0, 12),
            "delivery_start": f(0, 12), "delivery_end": f(0, 20), "commodity": "Test steel", "weight_lbs": "8000",
            "length_ft": "20", "width_ft": "8", "height_ft": "6", "equipment_type": "gooseneck_40", "notes": "n/a", "acc_tarp": "1"}


def test_staff_pages_require_login(client):
    client.post("/logout")
    for p in ("/staff", "/staff/approvals", "/staff/dispatch", "/shipper"):
        r = client.get(p, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_bad_login_rejected(client):
    r = client.post("/login", data={"email": "jeremy@eagle.local", "password": "nope"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_shipper_signup_create_load_quote_accept_and_ratecon_pdf(client):
    client.post("/logout")
    r = client.post("/signup", data={"company": "Test Co (FAKE)", "name": "Tess", "email": "tess@test.example", "password": "secret1"}, follow_redirects=True)
    assert r.status_code == 200 and "Test Co (FAKE)" in r.text
    r = client.post("/shipper/loads/new", data=_form(), follow_redirects=True)
    assert r.status_code == 200 and "Accept quote" in r.text
    lid = int(str(r.url).rsplit("/", 1)[1])
    assert "Line haul" in r.text and "Fuel surcharge" in r.text and "Tarping" in r.text
    assert "margin " not in r.text.lower().replace("margin:", "") and "est. cost" not in r.text.lower()      # internal numbers hidden from shippers
    qid = int(r.text.split("/shipper/quotes/")[1].split("/")[0])
    r = client.post(f"/shipper/quotes/{qid}/accept", follow_redirects=True)
    assert "Booked" in r.text and "Big Transport" in r.text
    rc_id = int(r.text.split("/shipper/ratecons/")[1].split(".")[0])
    pdf = client.get(f"/shipper/ratecons/{rc_id}.pdf")
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    assert "RATE CONFIRMATION" in client.get(f"/shipper/ratecons/{rc_id}.html").text


def test_shipper_cannot_see_other_shippers_loads(client):
    _login(client, "dispatch@acme-fake.example.test")
    assert client.get("/shipper").status_code == 200
    client.post("/logout")
    client.post("/signup", data={"company": "Other Co", "name": "Oz", "email": "oz@test.example", "password": "secret1"})
    assert client.get("/shipper/loads/1").status_code == 404           # belongs to a seeded shipper
    assert client.get("/staff", follow_redirects=False).status_code == 303


def test_invalid_load_form_is_rejected(client):
    _login(client, "dispatch@acme-fake.example.test")
    bad = _form(); bad["origin"] = "Atlantis, ZZ"
    r = client.post("/shipper/loads/new", data=bad)
    assert r.status_code == 400 and "find" in r.text and "Atlantis" in r.text
    bad = _form(); bad["weight_lbs"] = "0"
    assert client.post("/shipper/loads/new", data=bad).status_code == 400


def test_staff_can_approve_from_queue_and_audit_chain_stays_intact(client):
    _login(client, "jeremy@eagle.local")
    page = client.get("/staff/approvals")
    assert page.status_code == 200 and "Approve" in page.text
    rid = int(page.text.split("/staff/approvals/")[1].split("/")[0])
    r = client.post(f"/staff/approvals/{rid}/approve", follow_redirects=True)
    assert r.status_code == 200
    assert client.get("/api/health").json()["audit_chain_ok"] is True
    for p in ("/staff", "/staff/loads", "/staff/dispatch", "/staff/fleet", "/staff/rates", "/staff/payments", "/staff/audit"):
        assert client.get(p).status_code == 200, p
