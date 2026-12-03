"""Seed clearly-fake demo data. Safe to call repeatedly (only seeds an empty DB)."""
import json
from datetime import timedelta

from . import config, db, policy, workflow as wf
from .db import now_iso, row, rows, set_setting

DEMO_PASSWORD = "demo1234"
STAFF_EMAIL = "jeremy@eagle.local"
DRIVER_EMAIL = "driver1@eagle.local"
SHIPPERS = [
    ("Acme Fake Steel & Fabrication (DEMO)", "dispatch@acme-fake.example.test", "Pat Placeholder"),
    ("Fakeville Oilfield Supply (DEMO)", "logistics@fakeville-oil.example.test", "Sam Sample"),
    ("Not-Real Ranch & Fence LLC (DEMO)", "orders@notreal-ranch.example.test", "Robin Fakename"),
]


def fake_doc_image(kind: str, load_number: str) -> bytes:
    """A clearly-fake paper-looking PNG so thumbnails have something to show."""
    import io
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (600, 800), "white")
    d = ImageDraw.Draw(im)
    d.rectangle([20, 20, 580, 780], outline="#999", width=3)
    d.text((40, 40), f"FAKE {kind} - DEMO ONLY", fill="#c0392b")
    d.text((40, 70), f"Load {load_number}   Eagle Load Board prototype", fill="#333")
    for i in range(14):
        d.line([40, 140 + i * 40, 560, 140 + i * 40], fill="#ccc", width=2)
    d.text((40, 720), "Signature: ______________________", fill="#333")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _dt(base, days, hour, minute=0):
    return (base + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def seed(c, with_loads=True):
    if row(c, "SELECT 1 FROM users LIMIT 1"):
        return False
    with wf.tx(c):
        set_setting(c, "rate_model", config.DEFAULT_RATE_MODEL)
        set_setting(c, "dispatch_model", config.DEFAULT_DISPATCH_MODEL)
        set_setting(c, "operating_mode", "LEASED_ON")
        set_setting(c, "bt_written_authority", False)
        set_setting(c, "carrier_ack_required", True)
        set_setting(c, "lease_settlement_pct", 0.80)          # PLACEHOLDER until the BT lease is in hand
        policy.ensure_policies(c)
        bt = c.execute("INSERT INTO carriers(legal_name,usdot,mc,authority_status,is_self,is_authorized_carrier) VALUES(?,?,?,?,?,?)",
                       ("Big Transport", None, None, "ACTIVE (numbers not yet entered)", 0, 1)).lastrowid
        c.execute("INSERT INTO carriers(legal_name,usdot,mc,authority_status,is_self,is_authorized_carrier) VALUES(?,?,?,?,?,?)",
                  ("Eagle (legal entity name TBD)", None, None, "NOT_FILED", 1, 1))
        t1 = c.execute("""INSERT INTO trucks(unit_no,description,carrier_id,operating_mode,eld_vehicle_id,base_city,equipment_json,
                          deck_length_ft,capacity_lbs,active,is_demo,notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       ("truck-1", "2019 Ram 3500 + 40 ft gooseneck", bt, "LEASED_ON", "MOCK-ROCK-001", "Falcon, CO",
                        json.dumps(["gooseneck_40", "hotshot_flatbed", "partial_flatbed"]), 40, 14000, 1, 0,
                        "Capacity is a PLACEHOLDER - confirm GVWR/GCWR and trailer rating (CDL question open).")).lastrowid
        t2 = c.execute("""INSERT INTO trucks(unit_no,description,carrier_id,operating_mode,eld_vehicle_id,base_city,equipment_json,
                          deck_length_ft,capacity_lbs,active,is_demo,notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       ("truck-2", "DEMO ONLY: fictional 32 ft hotshot (planned unit, not real)", bt, "LEASED_ON", "MOCK-ROCK-002",
                        "Denver, CO", json.dumps(["hotshot_flatbed", "partial_flatbed"]), 32, 10000, 1, 1,
                        "Fictional unit so the scorer has something to compare against.")).lastrowid
        d1 = c.execute("INSERT INTO drivers(name,truck_id,eld_driver_id,is_demo) VALUES(?,?,?,?)",
                       ("Driver 1 (placeholder)", t1, "MOCK-DRV-001", 0)).lastrowid
        c.execute("INSERT INTO drivers(name,truck_id,eld_driver_id,is_demo) VALUES(?,?,?,?)",
                  ("Demo Driver 2 (fake)", t2, "MOCK-DRV-002", 1))
        for tid, city, la, lo, dr, sr, cy, ds in [(t1, "Falcon, CO", 38.9311, -104.6247, 9.0, 12.0, 58.0, "ON_DUTY_NOT_DRIVING"),
                                                  (t2, "Denver, CO", 39.7392, -104.9903, 11.0, 14.0, 41.0, "OFF_DUTY")]:
            c.execute("INSERT INTO eld_mock VALUES(?,?,?,?,?,?,?,?,?)", (tid, la, lo, city, dr, sr, cy, ds, now_iso()))
        c.execute("INSERT INTO users(email,name,role,pw_hash,phone,created_at) VALUES(?,?,?,?,?,?)",
                  (STAFF_EMAIL, "Jeremy", "staff", wf.hash_pw(DEMO_PASSWORD), "+1-555-0100", now_iso()))
        c.execute("INSERT INTO users(email,name,role,pw_hash,phone,driver_id,created_at) VALUES(?,?,?,?,?,?,?)",
                  (DRIVER_EMAIL, "Driver 1 (placeholder)", "driver", wf.hash_pw(DEMO_PASSWORD), "+1-555-0101", d1, now_iso()))
        for n, (company, email, name) in enumerate(SHIPPERS):
            sid = c.execute("INSERT INTO shippers(legal_name,billing_address,payment_terms,credit_status,is_demo,created_at) VALUES(?,?,?,?,?,?)",
                            (company, "123 Fake St, Nowhere, CO 00000", "Net 30", "DEMO", 1, now_iso())).lastrowid
            c.execute("INSERT INTO users(email,name,role,pw_hash,shipper_id,phone,created_at) VALUES(?,?,?,?,?,?,?)",
                      (email, name, "shipper", wf.hash_pw(DEMO_PASSWORD), sid, f"+1-555-01{42 + n}", now_iso()))
    from . import eld
    eld.poll_once(c)
    if with_loads:
        _seed_loads(c)
    return True


def _load(c, shipper_email, **kw):
    u = row(c, "SELECT * FROM users WHERE email=?", (shipper_email,))
    base = wf.now()
    f = {"origin": kw["o"], "destination": kw["d"], "equipment_type": kw.get("eq", "gooseneck_40"),
         "commodity": kw["what"], "weight_lbs": str(kw["lb"]), "length_ft": str(kw.get("len", "")),
         "width_ft": str(kw.get("w", "")), "height_ft": str(kw.get("h", "")), "notes": kw.get("notes", ""),
         "pickup_start": _dt(base, *kw["pu"][:2]), "pickup_end": _dt(base, kw["pu"][0], kw["pu"][2]),
         "delivery_start": _dt(base, *kw["dl"][:2]), "delivery_end": _dt(base, kw["dl"][0], kw["dl"][2])}
    for k, v in kw.get("extra", {}).items():
        f[k] = v
    fields = wf.parse_load_form(f, c)
    return wf.create_load(c, u["shipper_id"], u["id"], f"shipper:{shipper_email}", fields)


def _approve_pending(c, kind):
    for r in rows(c, "SELECT * FROM approval_requests WHERE status='PENDING' AND kind=?", (kind,)):
        wf.decide_approval(c, r["id"], True, "staff:jeremy(seed)", "seed data")


def _accept(c, lid):
    q = row(c, "SELECT * FROM quotes WHERE load_id=? AND status='OFFERED'", (lid,))
    wf.accept_quote(c, q["id"], "shipper:seed")


def _approve_for(c, lid, kind):
    for r in rows(c, "SELECT ar.* FROM approval_requests ar WHERE ar.status='PENDING' AND ar.kind=?", (kind,)):
        subj = {"QUOTE": "SELECT load_id FROM quotes WHERE id=?", "RATECON": "SELECT load_id FROM rate_cons WHERE id=?"}[kind]
        if row(c, subj, (r["subject_id"],))["load_id"] == lid:
            wf.decide_approval(c, r["id"], True, "staff:jeremy(seed)", "seed data")


def _seed_loads(c):
    acme, fake, ranch = (s[1] for s in SHIPPERS)
    # Fast local load -> auto lane end to end (quote < $1k): booked, unassigned
    a = _load(c, acme, o="Colorado Springs, CO", d="Denver, CO", what="Steel beams", lb=9000, len=20, pu=(1, 8, 12), dl=(1, 12, 20))
    _accept(c, a)
    r = _load(c, ranch, o="Falcon, CO", d="Fort Collins, CO", eq="hotshot_flatbed", what="Fence posts (pallets)", lb=5000, len=16,
              pu=(1, 13, 17), dl=(2, 8, 17), notes="Call 30 min before arrival", extra={"acc_tarp": "1"})
    _accept(c, r)
    # Heavy partial flatbed - in the niche, but no Eagle truck fits the weight (shows the capacity hard gate)
    v = _load(c, fake, o="Denver, CO", d="Kansas City, MO", eq="partial_flatbed", what="Boxed oilfield parts", lb=22000, len=24,
              pu=(2, 8, 12), dl=(3, 8, 20))
    _approve_for(c, v, "QUOTE"); _accept(c, v); _approve_for(c, v, "RATECON")
    # Instant quote sitting there for the shipper to accept or decline
    _load(c, acme, o="Denver, CO", d="Cheyenne, WY", eq="hotshot_flatbed", what="Rebar bundles", lb=6000, len=20,
          pu=(2, 13, 17), dl=(2, 17, 22))
    # Big load: waiting on Jeremy for the QUOTE
    _load(c, fake, o="Denver, CO", d="Midland, TX", what="Drill pipe", lb=12500, len=38, pu=(2, 7, 11), dl=(4, 8, 18),
          notes="Strap and chain; yard has a forklift")
    # Accepted: waiting on Jeremy for the RATE CON
    m = _load(c, acme, o="Colorado Springs, CO", d="Oklahoma City, OK", eq="hotshot_flatbed", what="Welded frames", lb=7500, len=24,
              pu=(3, 8, 12), dl=(4, 8, 18))
    _approve_for(c, m, "QUOTE"); _accept(c, m)
    # Big load that is fully booked: assigning it needs Jeremy's approval (exposure >= $1k)
    b = _load(c, acme, o="Fort Collins, CO", d="Salt Lake City, UT", what="Fabricated trusses", lb=11000, len=36,
              pu=(2, 10, 15), dl=(3, 8, 18))
    _approve_for(c, b, "QUOTE"); _accept(c, b); _approve_for(c, b, "RATECON")
    # Oversize: cheap, but always needs a human regardless of dollars
    _load(c, ranch, o="Greeley, CO", d="Fort Collins, CO", what="Livestock shelter (wide load)", lb=6000, len=30, w=9.5, h=9,
          pu=(2, 9, 12), dl=(2, 13, 19), extra={"acc_oversize_handling": "1"})
    # History: delivered, invoiced and paid, windows moved into the past
    h = _load(c, ranch, o="Pueblo, CO", d="Colorado Springs, CO", eq="hotshot_flatbed", what="Hay equipment", lb=4000, len=14,
              pu=(1, 8, 12), dl=(1, 12, 18))
    _accept(c, h)
    # assign directly (windows are in the future at seed time), then deliver and shift to the past
    wf.assign_load(c, h, row(c, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"], "agent:seed")
    for a_ in rows(c, "SELECT id FROM assignments WHERE load_id=?", (h,)):
        wf.carrier_ack(c, a_["id"], "staff:jeremy(seed)")
    wf.upload_document(c, h, "BOL", "bol-EL-1009.png", fake_doc_image("BOL", "EL-1009"), "driver:seed")
    wf.upload_document(c, h, "POD", "pod-EL-1009.png", fake_doc_image("POD", "EL-1009"), "driver:seed")
    inv = row(c, "SELECT * FROM invoices WHERE load_id=?", (h,))
    wf.record_payment(c, "IN", "Not-Real Ranch & Fence LLC (DEMO)", inv["total_cents"] / 100, "ACH", "Payment for " + inv["invoice_no"], inv["id"], "staff:jeremy(seed)")
    from datetime import datetime
    L = row(c, "SELECT * FROM loads WHERE id=?", (h,))
    shifted = {k: (datetime.fromisoformat(L[k]) - timedelta(days=6)).isoformat(timespec="minutes")
               for k in ("pickup_start", "pickup_end", "delivery_start", "delivery_end")}
    c.execute("UPDATE loads SET pickup_start=?, pickup_end=?, delivery_start=?, delivery_end=? WHERE id=?",
              (shifted["pickup_start"], shifted["pickup_end"], shifted["delivery_start"], shifted["delivery_end"], h))
    # the history load must not block truck-1 for the live dispatch demo
    c.execute("UPDATE assignments SET status='COMPLETED' WHERE load_id=?", (h,))
    # truck-1 now has a real assignment so /driver and the maps have something to show (auto lane: < $1k)
    wf.assign_load(c, a, row(c, "SELECT id FROM trucks WHERE unit_no='truck-1'")["id"], "agent:seed")
