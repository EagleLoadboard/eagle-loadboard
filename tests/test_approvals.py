import sqlite3
from datetime import timedelta

import pytest

from app import audit, db, eld, policy, workflow as wf
from tests.conftest import make_load, png_bytes


# ---- pure policy ------------------------------------------------------------
@pytest.mark.parametrize("cents,needs", [(0, False), (99_999, False), (100_000, True), (100_001, True), (250_000, True)])
def test_threshold_boundary(cents, needs):
    assert policy.decide(cents).needs_approval is needs


def test_exactly_one_thousand_dollars_needs_approval():
    d = policy.decide(100_000)
    assert d.path == "HITL_REQUIRED" and "amount" in d.reasons[0]


def test_always_human_reasons_force_hitl_even_for_tiny_amounts():
    d = policy.decide(100, always_hitl=["hazmat"])
    assert d.needs_approval and d.reasons == ["hazmat"]


def test_policy_threshold_is_data_driven(conn):
    assert policy.evaluate(conn, "QUOTE", 50_000).path == "AUTO_RUN"
    policy.set_threshold(conn, "QUOTE", 40_000, "staff:jeremy")
    assert policy.evaluate(conn, "QUOTE", 50_000).path == "HITL_REQUIRED"
    assert policy.evaluate(conn, "RATECON", 50_000).path == "AUTO_RUN"       # other scopes unaffected


# ---- quote gate ---------------------------------------------------------------
def test_small_quote_auto_runs_and_is_logged(conn, shipper):
    lid = make_load(conn, shipper)                                      # CS -> Denver, minimum charge $350
    q = db.row(conn, "SELECT * FROM quotes WHERE load_id=?", (lid,))
    assert q["total_cents"] < 100_000 and q["status"] == "OFFERED" and q["auto_approved"] == 1
    assert db.row(conn, "SELECT COUNT(*) n FROM approval_requests")["n"] == 0
    a = db.row(conn, "SELECT * FROM audit_log WHERE action='auto_run.quote'")
    assert a and a["auto_approved"] == 1 and a["policy_decision"] == "AUTO_RUN" and a["amount_cents"] == q["total_cents"]


def test_big_quote_waits_for_jeremy_then_can_be_accepted(conn, shipper):
    lid = make_load(conn, shipper, dest="Dallas, TX", days=3)
    q = db.row(conn, "SELECT * FROM quotes WHERE load_id=?", (lid,))
    assert q["total_cents"] >= 100_000 and q["status"] == "PENDING_APPROVAL" and q["auto_approved"] == 0
    with pytest.raises(ValueError):
        wf.accept_quote(conn, q["id"], "shipper:x")                      # not offered yet
    req = db.row(conn, "SELECT * FROM approval_requests WHERE kind='QUOTE'")
    assert req["status"] == "PENDING" and req["policy_threshold_snapshot"] == 100_000
    wf.decide_approval(conn, req["id"], True, "staff:jeremy")
    assert db.row(conn, "SELECT status FROM quotes WHERE id=?", (q["id"],))["status"] == "OFFERED"
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "QUOTE_OFFERED"


def test_rejected_quote_blocks_load(conn, shipper):
    lid = make_load(conn, shipper, dest="Dallas, TX", days=3)
    req = db.row(conn, "SELECT * FROM approval_requests WHERE kind='QUOTE'")
    wf.decide_approval(conn, req["id"], False, "staff:jeremy", "too cheap")
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "QUOTE_REJECTED"
    with pytest.raises(ValueError):
        wf.decide_approval(conn, req["id"], True, "staff:jeremy")        # already decided


def test_hazmat_always_needs_human_even_when_cheap(conn, shipper):
    lid = make_load(conn, shipper, hazmat=True)
    q = db.row(conn, "SELECT * FROM quotes WHERE load_id=?", (lid,))
    assert q["total_cents"] < 100_000 and q["status"] == "PENDING_APPROVAL"
    assert "hazmat" in db.row(conn, "SELECT hitl_reasons FROM approval_requests")["hitl_reasons"]


def test_oversize_width_always_needs_human(conn, shipper):
    lid = make_load(conn, shipper, width=9.5)
    assert db.row(conn, "SELECT status FROM quotes WHERE load_id=?", (lid,))["status"] == "PENDING_APPROVAL"


# ---- tender / rate con --------------------------------------------------------
def test_small_load_auto_flows_to_booked_with_ratecon_under_BT(conn, shipper):
    lid = make_load(conn, shipper)
    q = db.row(conn, "SELECT * FROM quotes WHERE load_id=?", (lid,))
    wf.accept_quote(conn, q["id"], "shipper:x")
    L = db.row(conn, "SELECT * FROM loads WHERE id=?", (lid,))
    rc = db.row(conn, "SELECT * FROM rate_cons WHERE load_id=?", (lid,))
    bt = db.row(conn, "SELECT * FROM carriers WHERE legal_name='Big Transport'")
    assert L["status"] == "BOOKED" and L["operating_mode_at_booking"] == "LEASED_ON"
    assert rc["status"] == "ISSUED" and rc["auto_approved"] == 1 and rc["issuer_carrier_id"] == bt["id"]
    assert "Big Transport" in rc["html"] and "LEASED_ON" in rc["html"] and "DRAFT" in rc["html"]    # no BT written authority yet


def test_own_authority_mode_changes_carrier_of_record(conn, shipper):
    wf.switch_mode(conn, "OWN_AUTHORITY")
    lid = make_load(conn, shipper)
    wf.accept_quote(conn, db.row(conn, "SELECT id FROM quotes WHERE load_id=?", (lid,))["id"], "shipper:x")
    rc = db.row(conn, "SELECT * FROM rate_cons WHERE load_id=?", (lid,))
    me = db.row(conn, "SELECT * FROM carriers WHERE is_self=1")
    assert rc["issuer_carrier_id"] == me["id"] and "OWN_AUTHORITY" in rc["html"] and "TEST ONLY" in rc["html"]
    assert db.row(conn, "SELECT action FROM audit_log WHERE action='operating_mode.changed'")


def test_big_ratecon_needs_second_approval(conn, shipper):
    lid = make_load(conn, shipper, dest="Dallas, TX", days=3)
    wf.decide_approval(conn, db.row(conn, "SELECT id FROM approval_requests WHERE kind='QUOTE'")["id"], True, "staff:jeremy")
    wf.accept_quote(conn, db.row(conn, "SELECT id FROM quotes WHERE load_id=?", (lid,))["id"], "shipper:x")
    rc = db.row(conn, "SELECT * FROM rate_cons WHERE load_id=?", (lid,))
    assert rc["status"] == "PENDING_APPROVAL" and rc["html"] is None
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "RATECON_PENDING_APPROVAL"
    wf.decide_approval(conn, db.row(conn, "SELECT id FROM approval_requests WHERE kind='RATECON'")["id"], True, "staff:jeremy")
    assert db.row(conn, "SELECT status FROM rate_cons WHERE id=?", (rc["id"],))["status"] == "ISSUED"
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "BOOKED"


# ---- dispatch / payments --------------------------------------------------------
def _booked(conn, shipper, **kw):
    lid = make_load(conn, shipper, **kw)
    for r in db.rows(conn, "SELECT id FROM approval_requests WHERE status='PENDING'"):
        wf.decide_approval(conn, r["id"], True, "staff:jeremy")
    wf.accept_quote(conn, db.row(conn, "SELECT id FROM quotes WHERE load_id=? AND status='OFFERED'", (lid,))["id"], "shipper:x")
    for r in db.rows(conn, "SELECT id FROM approval_requests WHERE status='PENDING'"):
        wf.decide_approval(conn, r["id"], True, "staff:jeremy")
    return lid


def test_assignment_under_threshold_auto_runs(conn, shipper):
    lid = _booked(conn, shipper)
    t1 = db.row(conn, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"]
    aid = wf.assign_load(conn, lid, t1)
    a = db.row(conn, "SELECT * FROM assignments WHERE id=?", (aid,))
    assert a["status"] == "ACTIVE" and a["auto_approved"] == 1 and a["carrier_ack_required"] == 1
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "DISPATCHED"


def test_assignment_over_threshold_needs_approval(conn, shipper):
    lid = _booked(conn, shipper, dest="Salt Lake City, UT", origin="Fort Collins, CO", days=3, length=30)
    t1 = db.row(conn, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"]
    aid = wf.assign_load(conn, lid, t1)
    assert db.row(conn, "SELECT status FROM assignments WHERE id=?", (aid,))["status"] == "PENDING_APPROVAL"
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "DISPATCH_PENDING_APPROVAL"
    req = db.row(conn, "SELECT * FROM approval_requests WHERE kind='ASSIGNMENT' AND status='PENDING'")
    wf.decide_approval(conn, req["id"], False, "staff:jeremy", "not this one")
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "BOOKED"


def test_infeasible_assignment_is_blocked_and_logged(conn, shipper):
    lid = _booked(conn, shipper)
    eld.set_mock_state(conn, db.row(conn, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"], cycle_rem_h=0.5)
    eld.poll_once(conn)
    with pytest.raises(ValueError, match="HOS"):
        wf.assign_load(conn, lid, db.row(conn, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"])
    assert db.row(conn, "SELECT 1 FROM audit_log WHERE action='dispatch.blocked_infeasible'")
    assert db.row(conn, "SELECT COUNT(*) n FROM assignments")["n"] == 0


def test_payment_threshold(conn):
    small = wf.record_payment(conn, "OUT", "Fake Fuel Co", 999.99, memo="fuel")
    big = wf.record_payment(conn, "OUT", "Fake Fuel Co", 1000.00, memo="tires")
    assert db.row(conn, "SELECT status, auto_approved FROM payments WHERE id=?", (small,)) == {"status": "COMPLETED", "auto_approved": 1}
    assert db.row(conn, "SELECT status FROM payments WHERE id=?", (big,))["status"] == "PENDING_APPROVAL"
    req = db.row(conn, "SELECT * FROM approval_requests WHERE kind='PAYMENT'")
    assert req["amount_cents"] == 100_000
    wf.decide_approval(conn, req["id"], True, "staff:jeremy")
    assert db.row(conn, "SELECT status FROM payments WHERE id=?", (big,))["status"] == "COMPLETED"


def test_delivery_creates_invoice_and_payment_marks_paid(conn, shipper):
    lid = _booked(conn, shipper)
    wf.assign_load(conn, lid, db.row(conn, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"])
    wf.upload_document(conn, lid, "BOL", "bol.png", png_bytes("BOL"), "driver:t")
    wf.upload_document(conn, lid, "POD", "pod.png", png_bytes("POD"), "driver:t")
    inv = db.row(conn, "SELECT * FROM invoices WHERE load_id=?", (lid,))
    assert inv["status"] == "ISSUED" and inv["settlement_expected_cents"]
    wf.record_payment(conn, "IN", "Shipper", inv["total_cents"] / 100, invoice_id=inv["id"])
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "PAID"


def test_pending_requests_expire_and_never_auto_approve(conn, shipper):
    lid = make_load(conn, shipper, dest="Dallas, TX", days=3)
    conn.execute("UPDATE approval_requests SET expires_at=?", ((wf.now() - timedelta(hours=1)).isoformat(),))
    wf.expire_stale(conn)
    assert db.row(conn, "SELECT status FROM approval_requests")["status"] == "EXPIRED"
    assert db.row(conn, "SELECT status FROM quotes WHERE load_id=?", (lid,))["status"] == "REJECTED"
    with pytest.raises(ValueError):
        wf.decide_approval(conn, 1, True, "staff:jeremy")


# ---- audit chain ---------------------------------------------------------------------
def test_audit_chain_links_and_verifies(conn, shipper):
    make_load(conn, shipper); make_load(conn, shipper, dest="Dallas, TX", days=3)
    ok, n, bad = audit.verify(conn)
    assert ok and n >= 4 and bad is None
    rows = db.rows(conn, "SELECT prev_hash, entry_hash FROM audit_log ORDER BY id")
    assert rows[0]["prev_hash"] == audit.GENESIS
    assert all(rows[i]["prev_hash"] == rows[i - 1]["entry_hash"] for i in range(1, len(rows)))


def test_audit_log_is_append_only(conn, shipper):
    make_load(conn, shipper)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE audit_log SET actor='mallory' WHERE id=1")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM audit_log WHERE id=1")


def test_audit_tampering_is_detected_even_if_triggers_are_dropped(conn, shipper):
    make_load(conn, shipper); make_load(conn, shipper)
    conn.execute("DROP TRIGGER audit_no_update")
    conn.execute("UPDATE audit_log SET amount_cents=1 WHERE id=3")
    ok, _, bad = audit.verify(conn)
    assert not ok and bad == 3
