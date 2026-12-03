"""Listing-only board (BOARD_MODE=listing_only): the public launch mode while Eagle has NO broker authority.

What this module does (and deliberately does NOT do), so Eagle stays outside the 49 CFR 371.2 definition of a broker:
  * Shippers post hotshot / partial flatbed loads WITH THEIR OWN contact info and, optionally, their own target rate.
  * Registered carriers browse open loads and call / email the shipper DIRECTLY.
  * Eagle never quotes, sets or negotiates a rate, never assigns or tenders a load to a carrier, never issues a rate
    confirmation, never invoices freight and never collects or pays freight money. There are no such functions here,
    and the full-ops routes that do those things are switched off in this mode (see main.py `board_mode_gate`).
"""
import json
import re
from datetime import date, datetime, timedelta

from . import audit, config, notifications
from .db import now_iso, row, rows
from .workflow import hash_pw, tx

LISTING_STATUSES = {"OPEN": "Open", "COVERED": "Covered (shipper found a truck)", "CLOSED": "Closed / cancelled"}
RATE_BASES = {"flat": "flat", "per_mile": "per mile"}
MAX_WEIGHT_LBS = 48_000          # sanity ceiling for a partial on a 48 ft flatbed; hotshot loads are far lighter


def _clean(s, n=200):
    return re.sub(r"\s+", " ", (s or "").strip())[:n]


def _phone(p):
    p = _clean(p, 40)
    if len(re.sub(r"\D", "", p)) < 10:
        raise ValueError("A direct phone number with area code is required")
    return p


def _email(e):
    e = (e or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e):
        raise ValueError("A valid email address is required")
    return e


def _password(pw):
    if len(pw or "") < 8:
        raise ValueError("Password must be at least 8 characters")
    return pw


def _new_user(c, email, name, role, password, phone, shipper_id=None):
    if row(c, "SELECT 1 FROM users WHERE email=?", (email,)):
        raise ValueError("That email is already registered. Sign in instead.")
    return c.execute("INSERT INTO users(email,name,role,pw_hash,shipper_id,phone,created_at) VALUES(?,?,?,?,?,?,?)",
                     (email, name, role, hash_pw(password), shipper_id, phone, now_iso())).lastrowid


# ---------------------------------------------------------------- sign-up
def signup_shipper(c, company, name, email, phone, password):
    company, name = _clean(company), _clean(name, 120)
    if not company or not name:
        raise ValueError("Company and your name are required")
    email, phone, password = _email(email), _phone(phone), _password(password)
    with tx(c):
        sid = c.execute("INSERT INTO shippers(legal_name,payment_terms,credit_status,created_at) VALUES(?,?,?,?)",
                        (company, "n/a (listing board)", "LISTING", now_iso())).lastrowid
        uid = _new_user(c, email, name, "shipper", password, phone, sid)
        audit.log(c, f"shipper:{email}", "listing.shipper_signup", "user", uid, payload={"company": company})
    notifications.notify_direct(
        c, "shipper_welcome", email, name, "Welcome to the Eagle load board",
        f"Hi {name}, your Eagle shipper account for {company} is ready. Post hotshot and partial flatbed loads free at "
        f"{config.PUBLIC_BASE_URL}/shipper/listings/new. Carriers will call or email you directly.\n\n{config.LISTING_NOTICE}")
    return uid


def parse_usdot(v):
    d = re.sub(r"\D", "", v or "")
    if not 1 <= len(d) <= 8:
        raise ValueError("USDOT number is required (1-8 digits)")
    return d


def parse_mc(v):
    if not (v or "").strip():
        return None
    d = re.sub(r"\D", "", v)
    if not 1 <= len(d) <= 8:
        raise ValueError("MC number should be 1-8 digits (or leave it blank)")
    return d


def signup_carrier(c, company, contact_name, email, phone, password, usdot, mc, equipment, home_base):
    company, contact_name, home_base = _clean(company), _clean(contact_name, 120), _clean(home_base, 120)
    if not company or not contact_name or not home_base:
        raise ValueError("Company name, contact name and home base are required")
    eq = [e for e in (equipment or []) if e in config.EQUIPMENT_TYPES]
    if not eq:
        raise ValueError("Pick at least one equipment type (this board is hotshot and partial flatbed only)")
    email, phone, password = _email(email), _phone(phone), _password(password)
    dot, mcn = parse_usdot(usdot), parse_mc(mc)
    with tx(c):
        uid = _new_user(c, email, contact_name, "carrier", password, phone)
        c.execute("""INSERT INTO carrier_profiles(user_id,company,usdot,mc,equipment_json,home_base,contact_name,phone,email,created_at)
                     VALUES(?,?,?,?,?,?,?,?,?,?)""", (uid, company, dot, mcn, json.dumps(eq), home_base, contact_name, phone, email, now_iso()))
        audit.log(c, f"carrier:{email}", "listing.carrier_signup", "user", uid, payload={"company": company, "usdot": dot, "mc": mcn})
    notifications.notify_direct(
        c, "carrier_welcome", email, contact_name, "Your Eagle carrier account is ready",
        f"Hi {contact_name}, {company} (USDOT {dot}) can now browse hotshot and partial flatbed loads at {config.PUBLIC_BASE_URL}/board "
        f"and contact shippers directly.\n\n{config.LISTING_NOTICE}")
    return uid


def carrier_profile(c, user_id):
    p = row(c, "SELECT * FROM carrier_profiles WHERE user_id=?", (user_id,))
    if p:
        p["equipment"] = json.loads(p["equipment_json"])
    return p


# ---------------------------------------------------------------- listings
def _date(v, label, required=True):
    v = (v or "").strip()
    if not v:
        if required:
            raise ValueError(f"{label} is required")
        return None
    try:
        return date.fromisoformat(v[:10]).isoformat()
    except ValueError:
        raise ValueError(f"{label} must be a date (YYYY-MM-DD)")


def parse_listing_form(f) -> dict:
    eq = (f.get("equipment_type") or "").strip()
    if eq == config.OTHER_EQUIPMENT or eq not in config.EQUIPMENT_TYPES:
        raise ValueError(config.NICHE_MESSAGE)
    out = {"origin": _clean(f.get("origin"), 120), "destination": _clean(f.get("destination"), 120),
           "commodity": _clean(f.get("commodity"), 200), "notes": _clean(f.get("notes"), 1000), "equipment_type": eq}
    for k, label in (("origin", "Pickup city"), ("destination", "Delivery city"), ("commodity", "Commodity")):
        if not out[k]:
            raise ValueError(f"{label} is required")
    try:
        w = int(float((f.get("weight_lbs") or "").replace(",", "")))
    except ValueError:
        raise ValueError("Weight (lb) is required")
    if not 1 <= w <= MAX_WEIGHT_LBS:
        raise ValueError(f"Weight must be between 1 and {MAX_WEIGHT_LBS:,} lb")
    if eq == "step_deck" and w > config.HOTSHOT_MAX_LBS:
        raise ValueError(config.STEP_DECK_MESSAGE.format(limit=config.HOTSHOT_MAX_LBS))
    out["weight_lbs"] = w
    ln = (f.get("length_ft") or "").strip()
    out["length_ft"] = None
    if ln:
        try:
            out["length_ft"] = float(ln)
        except ValueError:
            raise ValueError("Length must be a number of feet")
        if eq == "gooseneck_40" and out["length_ft"] > 40:
            raise ValueError("Gooseneck loads on this board are up to 40 ft")
    out["pickup_date"] = _date(f.get("pickup_date"), "Pickup date")
    out["delivery_date"] = _date(f.get("delivery_date"), "Delivery date", required=False)
    if out["delivery_date"] and out["delivery_date"] < out["pickup_date"]:
        raise ValueError("Delivery date can't be before the pickup date")
    tr = (f.get("target_rate") or "").replace("$", "").replace(",", "").strip()
    out["target_rate_cents"], out["rate_basis"] = None, None
    if tr:
        try:
            out["target_rate_cents"] = round(float(tr) * 100)
        except ValueError:
            raise ValueError("Target rate must be a dollar amount (or leave it blank)")
        if out["target_rate_cents"] <= 0:
            raise ValueError("Target rate must be more than $0 (or leave it blank)")
        out["rate_basis"] = f.get("rate_basis") if f.get("rate_basis") in RATE_BASES else "flat"
    out["tarp"] = 1 if f.get("tarp") else 0
    out["hazmat"] = 1 if f.get("hazmat") else 0
    out["contact_name"] = _clean(f.get("contact_name"), 120)
    if not out["contact_name"]:
        raise ValueError("Contact name is required")
    out["contact_phone"], out["contact_email"] = _phone(f.get("contact_phone")), _email(f.get("contact_email"))
    return out


def create_listing(c, user, fields, is_demo=False):
    shipper = row(c, "SELECT * FROM shippers WHERE id=?", (user["shipper_id"],))
    with tx(c):
        lid = c.execute("""INSERT INTO listings(shipper_user_id,company,contact_name,contact_phone,contact_email,origin,destination,
                             equipment_type,pickup_date,delivery_date,commodity,weight_lbs,length_ft,tarp,hazmat,target_rate_cents,
                             rate_basis,notes,status,is_demo,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (user["id"], shipper["legal_name"] if shipper else user["name"], fields["contact_name"], fields["contact_phone"],
                         fields["contact_email"], fields["origin"], fields["destination"], fields["equipment_type"], fields["pickup_date"],
                         fields["delivery_date"], fields["commodity"], fields["weight_lbs"], fields["length_ft"], fields["tarp"],
                         fields["hazmat"], fields["target_rate_cents"], fields["rate_basis"], fields["notes"], "OPEN",
                         1 if is_demo else 0, now_iso())).lastrowid
        ref = f"EB-{lid:05d}"
        c.execute("UPDATE listings SET ref=? WHERE id=?", (ref, lid))
        audit.log(c, f"shipper:{user['email']}", "listing.posted", "listing", lid,
                  payload={"ref": ref, "lane": f"{fields['origin']} -> {fields['destination']}", "equipment": fields["equipment_type"]})
    if not is_demo:
        notifications.notify_direct(
            c, "listing_posted", user["email"], user["name"], f"Your load {ref} is live on Eagle",
            f"{ref}: {fields['origin']} -> {fields['destination']}, pickup {fields['pickup_date']}, "
            f"{config.EQUIPMENT_TYPES[fields['equipment_type']]}. Registered carriers will contact {fields['contact_name']} at "
            f"{fields['contact_phone']} / {fields['contact_email']} directly. Mark it covered when you've booked a truck: "
            f"{config.PUBLIC_BASE_URL}/shipper/listings\n\n{config.LISTING_NOTICE}")
    return lid


def set_listing_status(c, user, listing_id, status):
    if status not in LISTING_STATUSES:
        raise ValueError("Unknown status")
    L = row(c, "SELECT * FROM listings WHERE id=?", (listing_id,))
    if not L or (user["role"] != "staff" and L["shipper_user_id"] != user["id"]):
        raise LookupError("Listing not found")
    with tx(c):
        c.execute("UPDATE listings SET status=?, updated_at=? WHERE id=?", (status, now_iso(), listing_id))
        audit.log(c, f"{user['role']}:{user['email']}", "listing.status", "listing", listing_id, payload={"status": status})


def _stale_cutoff():
    return (date.today() - timedelta(days=1)).isoformat()


def open_listings(c, equipment="", origin="", destination=""):
    q = "SELECT * FROM listings WHERE status='OPEN' AND pickup_date>=?"
    args = [_stale_cutoff()]
    if equipment in config.EQUIPMENT_TYPES:
        q += " AND equipment_type=?"; args.append(equipment)
    if origin.strip():
        q += " AND origin LIKE ?"; args.append(f"%{origin.strip()}%")
    if destination.strip():
        q += " AND destination LIKE ?"; args.append(f"%{destination.strip()}%")
    return rows(c, q + " ORDER BY pickup_date, id DESC LIMIT 300", args)


def public_teaser(c, n=6):
    """Lanes only, NO contact info, for the logged-out landing page."""
    return rows(c, """SELECT ref, origin, destination, equipment_type, pickup_date, weight_lbs FROM listings
                      WHERE status='OPEN' AND pickup_date>=? ORDER BY id DESC LIMIT ?""", (_stale_cutoff(), n))


def log_contact_view(c, listing_id, carrier_user_id):
    c.execute("INSERT INTO listing_contact_views(listing_id,carrier_user_id,ts) VALUES(?,?,?)", (listing_id, carrier_user_id, now_iso()))


def bootstrap_admin(c):
    """Create the first staff login from ADMIN_EMAIL / ADMIN_PASSWORD (production DB without demo seed)."""
    if not config.ADMIN_EMAIL or not config.ADMIN_PASSWORD:
        return False
    if row(c, "SELECT 1 FROM users WHERE email=?", (config.ADMIN_EMAIL,)):
        return False
    _password(config.ADMIN_PASSWORD)
    with tx(c):
        uid = _new_user(c, config.ADMIN_EMAIL, config.ADMIN_NAME, "staff", config.ADMIN_PASSWORD, None)
        audit.log(c, "system", "auth.admin_bootstrap", "user", uid)
    return True


# ---------------------------------------------------------------- demo data (development only, SEED_DEMO=1)
DEMO_CARRIER_EMAIL = "carrier1@hotshot-fake.example.test"


def seed_listing_demo(c):
    """Fake listings + one fake carrier so the listing board has something to show locally. Clearly marked DEMO."""
    if row(c, "SELECT 1 FROM listings LIMIT 1"):
        return False
    from . import seed
    if not row(c, "SELECT 1 FROM users WHERE email=?", (DEMO_CARRIER_EMAIL,)):
        with tx(c):
            uid = _new_user(c, DEMO_CARRIER_EMAIL, "Dana Demo", "carrier", seed.DEMO_PASSWORD, "+1-555-0177")
            c.execute("""INSERT INTO carrier_profiles(user_id,company,usdot,mc,equipment_json,home_base,contact_name,phone,email,is_demo,created_at)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      (uid, "Fake Front Range Hotshot LLC (DEMO)", "0000001", "000001", json.dumps(["hotshot_flatbed", "gooseneck_40"]),
                       "Pueblo, CO", "Dana Demo", "+1-555-0177", DEMO_CARRIER_EMAIL, 1, now_iso()))
    d = date.today()
    demo = [
        (seed.SHIPPERS[0][1], "Colorado Springs, CO", "Denver, CO", "gooseneck_40", 1, "Steel pipe bundles (DEMO)", 9800, 32, 1, 0, 65000, "flat", "Dock-height pickup, forklift on site."),
        (seed.SHIPPERS[1][1], "Pueblo, CO", "Midland, TX", "hotshot_flatbed", 2, "Oilfield valves on pallets (DEMO)", 7200, 20, 0, 0, 280, "per_mile", "Tarp optional. Call before 4 pm."),
        (seed.SHIPPERS[2][1], "Fort Collins, CO", "Cheyenne, WY", "partial_flatbed", 1, "Ranch gate panels, 12 ft of deck (DEMO)", 3100, 12, 0, 0, None, None, "Shares a deck fine."),
        (seed.SHIPPERS[0][1], "Denver, CO", "Albuquerque, NM", "step_deck", 3, "Compact skid steer (DEMO)", 8900, 14, 0, 0, 120000, "flat", "Ramps required."),
        (seed.SHIPPERS[1][1], "Colorado Springs, CO", "Houston, TX", "hotshot_flatbed", 4, "Generator skid (DEMO)", 11500, 24, 1, 0, None, None, ""),
    ]
    for email, o, dst, eq, days, what, lb, ln, tarp, hz, rate, basis, notes in demo:
        u = row(c, "SELECT * FROM users WHERE email=?", (email,))
        if not u:
            continue
        create_listing(c, u, {"origin": o, "destination": dst, "equipment_type": eq, "pickup_date": (d + timedelta(days=days)).isoformat(),
                              "delivery_date": (d + timedelta(days=days + 1)).isoformat(), "commodity": what, "weight_lbs": lb,
                              "length_ft": ln, "tarp": tarp, "hazmat": hz, "target_rate_cents": rate, "rate_basis": basis, "notes": notes,
                              "contact_name": u["name"], "contact_phone": u["phone"] or "+1-555-0100", "contact_email": email}, is_demo=True)
    return True
