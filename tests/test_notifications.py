import urllib.request
from datetime import timedelta

import pytest

from app import config, db, notifications as nt, workflow as wf
from tests.conftest import dispatched_load, login, make_load, png_bytes


def events(conn, event=None):
    q = "SELECT * FROM outbox" + (" WHERE event=?" if event else "") + " ORDER BY id"
    return db.rows(conn, q, (event,) if event else ())


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("notifications must never touch the network")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.delenv("EAGLE_SMS_PROVIDER", raising=False)
    monkeypatch.delenv("EAGLE_EMAIL_PROVIDER", raising=False)


def test_quote_ready_goes_to_outbox_only(conn, shipper):
    make_load(conn, shipper)
    rows = events(conn, "quote_ready")
    assert {(r["channel"], r["provider"], r["status"]) for r in rows} == {("EMAIL", "outbox", "LOGGED"), ("SMS", "outbox", "LOGGED")}
    sms = next(r for r in rows if r["channel"] == "SMS")
    assert sms["to_addr"].startswith("+1-555-") and "EL-" in sms["body"] and "ready" in sms["body"]


def test_big_quote_notifies_jeremy_then_shipper_after_approval(conn, shipper):
    lid = make_load(conn, shipper, dest="Dallas, TX", days=3)
    assert events(conn, "quote_ready") == []                                  # held back until approved
    need = events(conn, "approval_needed")
    assert {(r["channel"], r["to_addr"]) for r in need} == {("EMAIL", "jeremy@eagle.local"), ("SMS", "+1-555-0100")}
    assert "QUOTE" in need[0]["subject"] and "/staff/approvals" in need[0]["body"]
    wf.decide_approval(conn, db.row(conn, "SELECT id FROM approval_requests")["id"], True, "staff:jeremy")
    assert len(events(conn, "quote_ready")) == 2


def test_full_lifecycle_emits_every_event(conn, shipper):
    lid = dispatched_load(conn, shipper)
    wf.upload_document(conn, lid, "BOL", "b.png", png_bytes(), "driver:t")
    wf.upload_document(conn, lid, "POD", "p.png", png_bytes(), "driver:t")
    seen = {r["event"] for r in events(conn)}
    assert {"quote_ready", "booked", "dispatched", "picked_up", "delivered"} <= seen
    disp = events(conn, "dispatched")
    assert {(r["to_name"], r["channel"]) for r in disp} == {("Pat Placeholder", "EMAIL"), ("Driver 1 (placeholder)", "SMS")}
    assert any(r["to_addr"] == "+1-555-0101" for r in disp)                   # driver gets the SMS
    assert all(r["status"] == "LOGGED" for r in events(conn))


def test_approval_expiring_warns_once(conn, shipper):
    make_load(conn, shipper, dest="Dallas, TX", days=3)
    assert nt.check_expiring(conn) == 0                                       # 48 h away: no warning
    soon = (wf.now() + timedelta(hours=3)).isoformat(timespec="seconds")
    conn.execute("UPDATE approval_requests SET expires_at=?", (soon,))
    assert nt.check_expiring(conn) == 1
    assert nt.check_expiring(conn) == 0                                       # only once
    rows = events(conn, "approval_expiring")
    assert len(rows) == 2 and "REJECTED" in rows[0]["body"]
    # an already-expired request is rejected by expire_stale, never auto-approved, and isn't "expiring" any more
    conn.execute("UPDATE approval_requests SET expires_at=?", ((wf.now() - timedelta(hours=1)).isoformat(timespec="seconds"),))
    wf.expire_stale(conn)
    assert db.row(conn, "SELECT status FROM approval_requests")["status"] == "EXPIRED"


def test_expire_stale_triggers_expiring_check(conn, shipper):
    make_load(conn, shipper, dest="Dallas, TX", days=3)
    conn.execute("UPDATE approval_requests SET expires_at=?", ((wf.now() + timedelta(hours=2)).isoformat(timespec="seconds"),))
    wf.expire_stale(conn)
    assert len(events(conn, "approval_expiring")) == 2


def test_missing_phone_is_skipped_not_failed(conn, shipper):
    conn.execute("UPDATE users SET phone=NULL WHERE id=?", (shipper["id"],))
    make_load(conn, shipper)
    sms = next(r for r in events(conn, "quote_ready") if r["channel"] == "SMS")
    assert sms["status"] == "SKIPPED" and "no phone" in sms["detail"]


def test_unknown_provider_falls_back_to_outbox(conn, shipper, monkeypatch):
    monkeypatch.setenv("EAGLE_SMS_PROVIDER", "twilio")
    monkeypatch.setenv("EAGLE_EMAIL_PROVIDER", "sendgrid")
    st = nt.provider_status()
    assert st["SMS"]["active"] == "outbox" and st["SMS"]["fell_back"] and st["EMAIL"]["active"] == "outbox"
    make_load(conn, shipper)
    assert all(r["provider"] == "outbox" for r in events(conn))


def test_pluggable_provider_is_used_for_its_channel(conn, shipper, monkeypatch):
    sent = []

    class Fake(nt.Provider):
        name = "fake"

        def send(self, msg):
            sent.append(msg)
            return "SENT", "fake provider (test)"
    monkeypatch.setitem(nt.PROVIDERS, "fake", Fake)
    monkeypatch.setenv("EAGLE_SMS_PROVIDER", "fake")
    make_load(conn, shipper)
    assert [m.channel for m in sent] == ["SMS"] and sent[0].event == "quote_ready"
    rows = events(conn, "quote_ready")
    assert {(r["channel"], r["provider"]) for r in rows} == {("SMS", "fake"), ("EMAIL", "outbox")}


def test_failing_provider_never_breaks_the_workflow(conn, shipper, monkeypatch):
    class Boom(nt.Provider):
        def send(self, msg):
            raise RuntimeError("provider down")
    monkeypatch.setitem(nt.PROVIDERS, "boom", Boom)
    monkeypatch.setenv("EAGLE_EMAIL_PROVIDER", "boom")
    lid = make_load(conn, shipper)
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "QUOTE_OFFERED"
    failed = [r for r in events(conn) if r["status"] == "FAILED"]
    assert failed and "provider down" in failed[0]["detail"]


def test_rollback_also_rolls_back_the_message(conn, shipper):
    with pytest.raises(RuntimeError):
        with wf.tx(conn):
            nt.notify(conn, "test")
            raise RuntimeError("boom")
    assert events(conn) == []


def test_outbox_page_and_test_message(fresh_client):
    c = fresh_client
    login(c, "jeremy@eagle.local")
    page = c.get("/staff/outbox")
    assert page.status_code == 200 and "nothing is sent" in page.text.lower() and "Quote ready" in page.text
    r = c.post("/staff/outbox/test", follow_redirects=True)
    assert "Test message" in r.text and "Nothing was sent" in r.text
    assert "SMS" in c.get("/staff/outbox?channel=SMS").text
    only = c.get("/staff/outbox?event=approval_needed").text
    assert "Approval needed" in only and "Quote ready</b>" not in only
    login(c, "dispatch@acme-fake.example.test")
    assert c.get("/staff/outbox", follow_redirects=False).status_code == 303   # shippers can't read the outbox
