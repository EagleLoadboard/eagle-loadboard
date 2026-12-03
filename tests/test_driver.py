from app import db, workflow as wf
from tests.conftest import dispatched_load, login, make_load, png_bytes


def cx():
    c = db.connect()
    return c


def test_driver_login_goes_to_phone_view_and_shows_todays_load(fresh_client):
    c = fresh_client
    assert login(c, "driver1@eagle.local") == "/driver"
    page = c.get("/driver").text
    assert 'name="viewport"' in page and "width=device-width" in page
    assert "EL-1001" in page and ("Today&#39;s load" in page or "Next load" in page)
    assert "Colorado Springs, CO" in page and "Denver, CO" in page
    assert "openstreetmap.org/?mlat" in page and "google.com/maps/dir" in page and "geo:" in page      # map links for both stops
    for label in ("En route to pickup", "At pickup", "Loaded", "En route to delivery", "Delivered"):
        assert label in page
    assert 'capture="environment"' in page and 'name="file"' in page                                  # camera upload
    assert "Hours of service" in page and "Drive left" in page and "9.0 h" in page                     # mock ELD clocks
    assert "Pre-trip DVIR" in page and "Gooseneck hitch" in page
    assert 'id="dmap"' in page


def test_driver_cannot_open_staff_or_shipper_pages(fresh_client):
    c = fresh_client
    login(c, "driver1@eagle.local")
    for p in ("/staff", "/shipper", "/staff/outbox", "/staff/dispatch"):
        assert c.get(p, follow_redirects=False).status_code == 303
    c.post("/logout")
    assert c.get("/driver", follow_redirects=False).status_code == 303
    login(c, "dispatch@acme-fake.example.test")
    assert c.get("/driver", follow_redirects=False).status_code == 303                                # shippers aren't drivers


def test_status_buttons_flow_with_gates(fresh_client):
    c = fresh_client
    login(c, "driver1@eagle.local")
    st = lambda s: c.post("/driver/status", data={"load_id": 1, "status": s}, follow_redirects=True).text
    assert "Status updated: En route to pickup" in st("ENROUTE_PICKUP")
    assert "Already past" in st("ENROUTE_PICKUP")
    assert "BOL first" in st("LOADED")                                    # can't be 'loaded' without the BOL
    assert "Status updated: At pickup" in st("AT_PICKUP")
    r = c.post("/driver/loads/1/documents", data={"doc_type": "BOL"}, files={"file": ("bol.jpg", png_bytes("BOL"), "image/png")}, follow_redirects=True)
    assert "BOL uploaded" in r.text and "marked loaded" in r.text and "/thumb" in r.text
    assert "Status updated: En route to delivery" in st("ENROUTE_DELIVERY")
    assert "POD to finish" in st("DELIVERED") or "POD" in st("DELIVERED")  # delivered needs the POD
    r = c.post("/driver/loads/1/documents", data={"doc_type": "POD"}, files={"file": ("pod.png", png_bytes("POD"), "image/png")}, follow_redirects=True)
    assert "Delivery complete" in r.text
    d = cx()
    L = d.execute("SELECT * FROM loads WHERE id=1").fetchone()
    assert L["status"] == "INVOICED" and L["driver_status"] == "DELIVERED"
    assert d.execute("SELECT COUNT(*) n FROM invoices WHERE load_id=1").fetchone()["n"] == 1
    ev = {r["event"] for r in d.execute("SELECT event FROM outbox WHERE load_id=1")}
    assert {"picked_up", "delivered"} <= ev
    # nothing left to do: the driver now sees the "no load" card
    assert "No load assigned" in c.get("/driver").text
    d.close()


def test_driver_cannot_touch_loads_that_arent_theirs(fresh_client):
    c = fresh_client
    login(c, "driver1@eagle.local")
    assert c.post("/driver/status", data={"load_id": 2, "status": "AT_PICKUP"}).status_code == 404       # EL-1002 isn't assigned
    r = c.post("/driver/loads/2/documents", data={"doc_type": "POD"}, files={"file": ("p.png", png_bytes(), "image/png")})
    assert r.status_code == 404
    assert c.post("/driver/status", data={"load_id": 1, "status": "BOGUS"}, follow_redirects=True).status_code == 200


def test_dvir_checklist_ok_and_defect_paths(fresh_client):
    from app.workflow import DVIR_ITEMS
    c = fresh_client
    login(c, "driver1@eagle.local")
    r = c.post("/driver/dvir", data={"item_brakes": "ok"}, follow_redirects=True)
    assert "Mark every item" in r.text
    all_ok = {f"item_{k}": "ok" for k, _ in DVIR_ITEMS}
    bad = dict(all_ok, item_tires="defect")
    assert "Describe the defect" in c.post("/driver/dvir", data=bad, follow_redirects=True).text
    r = c.post("/driver/dvir", data=dict(bad, notes="Left rear tire low tread"), follow_redirects=True)
    assert "DVIR submitted" in r.text and "1 defect(s) reported" in r.text
    d = cx()
    assert d.execute("SELECT defects FROM dvir_reports").fetchone()["defects"] == 1
    n = d.execute("SELECT COUNT(*) n FROM outbox WHERE event='dvir_defect'").fetchone()["n"]
    assert n == 2                                                                               # Jeremy: email + SMS (local outbox)
    r = c.post("/driver/dvir", data=all_ok, follow_redirects=True)
    assert "Completed - no defects" in r.text or "DVIR submitted" in r.text
    login(c, "jeremy@eagle.local")
    assert "Left rear tire" in c.get("/staff/fleet").text
    d.close()


def test_staff_can_preview_driver_screen(fresh_client):
    c = fresh_client
    login(c, "jeremy@eagle.local")
    page = c.get("/driver").text
    assert "Staff preview" in page and "EL-1001" in page


def test_hos_from_mock_eld_is_shown_live(fresh_client):
    c = fresh_client
    login(c, "jeremy@eagle.local")
    c.post("/staff/eld/mock/1", data={"city": "Pueblo, CO", "drive": "3.5", "shift": "6", "cycle": "20", "duty": "DRIVING"})
    page = c.get("/driver").text
    assert "3.5 h" in page and "20.0 h" in page and "Pueblo, CO" in page and "driving" in page


def test_unassigned_driver_view_has_no_load(conn, shipper):
    # pure workflow: a driver with nothing dispatched sees nothing
    drv = db.row(conn, "SELECT id FROM drivers WHERE is_demo=0")["id"]
    assert wf.driver_loads(conn, drv) == []
    lid = dispatched_load(conn, shipper)
    assert [l["id"] for l in wf.driver_loads(conn, drv)] == [lid]
