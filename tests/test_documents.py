import os

import pytest

from app import db, documents, workflow as wf
from tests.conftest import dispatched_load, login, make_load, pdf_bytes, png_bytes


def _upload_dir():
    return documents.upload_dir()


def test_bol_on_dispatched_load_marks_picked_up_and_makes_thumbnail(conn, shipper):
    lid = dispatched_load(conn, shipper)
    did = wf.upload_document(conn, lid, "BOL", "my bol.png", png_bytes("BOL"), "driver:t")
    d = db.row(conn, "SELECT * FROM documents WHERE id=?", (did,))
    L = db.row(conn, "SELECT * FROM loads WHERE id=?", (lid,))
    assert d["doc_type"] == "BOL" and d["mime"] == "image/png" and len(d["sha256"]) == 64
    assert L["status"] == "IN_TRANSIT" and L["driver_status"] == "LOADED"
    assert (_upload_dir() / d["stored_name"]).exists() and (_upload_dir() / "thumbs" / d["thumb_name"]).exists()
    a = db.row(conn, "SELECT * FROM audit_log WHERE action='document.uploaded.bol'")
    assert a and d["sha256"] in a["payload_json"]


def test_pod_delivers_and_unlocks_invoice_auto_under_1k(conn, shipper):
    lid = dispatched_load(conn, shipper)
    assert db.row(conn, "SELECT COUNT(*) n FROM invoices")["n"] == 0
    wf.upload_document(conn, lid, "BOL", "b.png", png_bytes(), "driver:t")
    assert db.row(conn, "SELECT COUNT(*) n FROM invoices")["n"] == 0          # BOL alone never invoices
    wf.upload_document(conn, lid, "POD", "p.png", png_bytes(), "driver:t")
    L = db.row(conn, "SELECT * FROM loads WHERE id=?", (lid,))
    inv = db.row(conn, "SELECT * FROM invoices WHERE load_id=?", (lid,))
    assert L["status"] == "INVOICED" and L["driver_status"] == "DELIVERED"
    assert inv["status"] == "ISSUED" and inv["auto_approved"] == 1 and inv["total_cents"] < 100_000


def test_pod_for_big_load_creates_invoice_that_waits_for_jeremy(conn, shipper):
    lid = dispatched_load(conn, shipper, dest="Salt Lake City, UT", origin="Fort Collins, CO", days=3, length=30)
    wf.upload_document(conn, lid, "POD", "p.pdf", pdf_bytes(), "driver:t")      # POD without a BOL still records the pickup
    inv = db.row(conn, "SELECT * FROM invoices WHERE load_id=?", (lid,))
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "DELIVERED"
    assert inv["total_cents"] >= 100_000 and inv["status"] == "PENDING_APPROVAL" and inv["auto_approved"] == 0
    req = db.row(conn, "SELECT * FROM approval_requests WHERE kind='INVOICE'")
    assert req["status"] == "PENDING"
    wf.decide_approval(conn, req["id"], True, "staff:jeremy")
    assert db.row(conn, "SELECT status FROM invoices WHERE id=?", (inv["id"],))["status"] == "ISSUED"
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "INVOICED"
    assert db.row(conn, "SELECT 1 FROM load_events WHERE load_id=? AND label='Pickup recorded' OR label='Picked up - in transit'", (lid,))


def test_pdf_gets_a_thumbnail_when_poppler_exists(conn, shipper):
    import shutil
    lid = dispatched_load(conn, shipper)
    did = wf.upload_document(conn, lid, "BOL", "scan.pdf", pdf_bytes(), "staff:jeremy")
    d = db.row(conn, "SELECT * FROM documents WHERE id=?", (did,))
    assert d["mime"] == "application/pdf"
    if shutil.which("pdftoppm"):
        assert d["thumb_name"] and (_upload_dir() / "thumbs" / d["thumb_name"]).exists()


def test_documents_need_a_dispatched_load(conn, shipper):
    lid = make_load(conn, shipper)                                  # quote offered only
    with pytest.raises(ValueError, match="dispatched"):
        wf.upload_document(conn, lid, "POD", "p.png", png_bytes(), "driver:t")
    assert db.row(conn, "SELECT COUNT(*) n FROM documents")["n"] == 0


def test_staff_delivery_shortcut_requires_pod(conn, shipper):
    lid = dispatched_load(conn, shipper)
    wf.advance_load(conn, lid, "IN_TRANSIT")
    with pytest.raises(ValueError, match="POD"):
        wf.advance_load(conn, lid, "DELIVERED")
    assert db.row(conn, "SELECT status FROM loads WHERE id=?", (lid,))["status"] == "IN_TRANSIT"


def test_bad_types_and_sizes_rejected_and_nothing_left_on_disk(conn, shipper, monkeypatch):
    lid = dispatched_load(conn, shipper)
    before = set(os.listdir(_upload_dir()))
    for name, data in [("evil.jpg", b"MZ\x90\x00 not an image"), ("x.png", b""), ("page.html", b"<script>alert(1)</script>"),
                       ("notes.txt", b"hello")]:
        with pytest.raises(ValueError):
            wf.upload_document(conn, lid, "BOL", name, data, "driver:t")
    monkeypatch.setattr(documents, "MAX_BYTES", 100)
    with pytest.raises(ValueError, match="too large"):
        wf.upload_document(conn, lid, "BOL", "big.png", png_bytes(size=(300, 300)), "driver:t")
    with pytest.raises(ValueError, match="BOL or POD"):
        wf.upload_document(conn, lid, "INVOICE", "a.png", png_bytes(), "driver:t")
    assert set(os.listdir(_upload_dir())) == before and db.row(conn, "SELECT COUNT(*) n FROM documents")["n"] == 0


def test_stored_names_are_random_and_filenames_sanitized(conn, shipper):
    lid = dispatched_load(conn, shipper)
    did = wf.upload_document(conn, lid, "BOL", "../../etc/passwd<script>.png", png_bytes(), "driver:t")
    d = db.row(conn, "SELECT * FROM documents WHERE id=?", (did,))
    assert "/" not in d["filename"] and "<" not in d["filename"] and ".." not in d["stored_name"]
    assert d["stored_name"] != d["filename"] and len(d["stored_name"]) > 30


def test_web_staff_upload_and_access_control(fresh_client):
    c = fresh_client
    login(c, "jeremy@eagle.local")
    r = c.post("/staff/loads/1/documents", data={"doc_type": "BOL"}, files={"file": ("bol.png", png_bytes("BOL"), "image/png")}, follow_redirects=True)
    assert r.status_code == 200 and "BOL uploaded" in r.text and "/files/" in r.text and "/thumb" in r.text
    r = c.post("/staff/loads/1/documents", data={"doc_type": "POD"}, files={"file": ("x.exe", b"MZ....", "image/png")}, follow_redirects=True)
    assert "Only photos" in r.text
    doc_id = db_first_doc(c)
    assert c.get(f"/files/{doc_id}").status_code == 200 and c.get(f"/files/{doc_id}/thumb").headers["content-type"] == "image/jpeg"
    # EL-1001 belongs to Acme: Acme can see it, another shipper can't, anonymous is bounced to login
    login(c, "dispatch@acme-fake.example.test")
    assert c.get(f"/files/{doc_id}").status_code == 200
    page = c.get("/shipper/loads/1")
    assert "/thumb" in page.text and 'name="file"' not in page.text            # shippers see thumbnails but can't upload
    login(c, "orders@notreal-ranch.example.test")
    assert c.get(f"/files/{doc_id}").status_code == 404
    c.post("/logout")
    assert c.get(f"/files/{doc_id}", follow_redirects=False).status_code == 303


def db_first_doc(c):
    from app import db as _db
    cx = _db.connect()
    try:
        return cx.execute("SELECT id FROM documents WHERE doc_type='BOL' ORDER BY id DESC LIMIT 1").fetchone()["id"]
    finally:
        cx.close()
