"""Business workflow: loads -> quotes -> tenders -> rate cons -> dispatch -> delivery/invoice/payments.

Every Quote / RateCon / Assignment / Invoice / Payment write path goes through `_gate()`, which applies the
$1,000 approval policy: >= threshold creates a PENDING ApprovalRequest (nothing executes); below it runs
immediately and writes an audit entry with auto_approved=true.
"""
import contextlib
import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import audit, config, db, dispatch, documents, eld, geocoder, llm, notifications, policy, quoting, ratecon, routing
from .db import get_setting, now_iso, row, rows, set_setting
from .geo import GeocodeError


# ---------------------------------------------------------------- helpers
@contextlib.contextmanager
def tx(c):
    if c.in_transaction:
        yield
        return
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def tz():
    return ZoneInfo(config.TZ_NAME)


def now():
    return datetime.now(tz())


def parse_local_dt(s: str) -> datetime:
    """'YYYY-MM-DDTHH:MM' from an <input type=datetime-local> -> aware datetime in the app zone."""
    try:
        d = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        raise ValueError(f"Bad date/time: {s!r}")
    return d.replace(tzinfo=tz()) if d.tzinfo is None else d


def hash_pw(pw: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 120_000)
    return salt.hex() + "$" + h.hex()


def verify_pw(pw: str, stored: str) -> bool:
    try:
        s, h = stored.split("$")
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(s), 120_000).hex(), h)
    except Exception:
        return False


def rate_model(c):
    return quoting.merged_model(get_setting(c, "rate_model", {}))


def dispatch_cfg(c):
    return get_setting(c, "dispatch_model", {})


def operating_mode(c):
    return get_setting(c, "operating_mode", "LEASED_ON")


def carrier_of_record(c, mode):
    if mode == "LEASED_ON":
        return row(c, "SELECT * FROM carriers WHERE is_authorized_carrier=1 AND is_self=0 ORDER BY id LIMIT 1")
    return row(c, "SELECT * FROM carriers WHERE is_self=1 ORDER BY id LIMIT 1")


def add_event(c, load_id, label, detail=None):
    c.execute("INSERT INTO load_events(load_id,ts,label,detail) VALUES(?,?,?,?)", (load_id, now_iso(), label, detail))


def set_load_status(c, load_id, status, label=None, detail=None):
    c.execute("UPDATE loads SET status=? WHERE id=?", (status, load_id))
    add_event(c, load_id, label or status, detail)


STATUS_LABELS = {
    "QUOTE_PENDING_APPROVAL": "Quote under review", "QUOTE_OFFERED": "Quote ready - awaiting your answer",
    "QUOTE_DECLINED": "Quote declined", "QUOTE_REJECTED": "Quote not approved by Eagle",
    "RATECON_PENDING_APPROVAL": "Accepted - rate confirmation under review", "BOOKED": "Booked - awaiting dispatch",
    "DISPATCH_PENDING_APPROVAL": "Booked - dispatch under review", "DISPATCHED": "Truck assigned",
    "IN_TRANSIT": "In transit", "DELIVERED": "Delivered", "INVOICED": "Invoiced", "PAID": "Paid",
    "CANCELLED": "Cancelled",
}


# ---------------------------------------------------------------- approvals
def expire_stale(c):
    notifications.check_expiring(c)
    for r in rows(c, "SELECT * FROM approval_requests WHERE status='PENDING' AND expires_at < ?", (now_iso(),)):
        with tx(c):
            c.execute("UPDATE approval_requests SET status='EXPIRED', decided_by='system', decided_at=? WHERE id=?",
                      (now_iso(), r["id"]))
            audit.log(c, "system", "approval.expired", r["subject_type"], r["subject_id"], r["amount_cents"],
                      "EXPIRED", False, {"approval_request_id": r["id"], "never_auto_approved": True})
            _apply_outcome(c, r, approved=False, reason="expired")


def _gate(c, kind, subject_type, subject_id, amount_cents, summary, proposed_by, always_hitl=()):
    """Returns (decision, approval_id or None). Caller sets subject status from decision.needs_approval."""
    d = policy.evaluate(c, kind, amount_cents, always_hitl)
    if d.needs_approval:
        rid = policy.create_request(c, kind, subject_type, subject_id, d, summary, proposed_by)
        return d, rid
    audit.log(c, proposed_by, f"auto_run.{kind.lower()}", subject_type, subject_id, amount_cents,
              "AUTO_RUN", True, {"summary": summary, "threshold_cents": d.threshold_cents})
    return d, None


def decide_approval(c, req_id, approve: bool, by: str, reason: str = ""):
    expire_stale(c)
    with tx(c):
        r = row(c, "SELECT * FROM approval_requests WHERE id=?", (req_id,))
        if not r:
            raise ValueError("No such approval request")
        if r["status"] != "PENDING":
            raise ValueError(f"Request already {r['status']}")
        c.execute("UPDATE approval_requests SET status=?, decided_by=?, decided_at=?, reason=? WHERE id=?",
                  ("APPROVED" if approve else "REJECTED", by, now_iso(), reason, req_id))
        audit.log(c, by, "approval." + ("approved" if approve else "rejected"), r["subject_type"], r["subject_id"],
                  r["amount_cents"], "HITL_REQUIRED", False, {"approval_request_id": req_id, "reason": reason, "kind": r["kind"]})
        _apply_outcome(c, r, approve, reason)


def _apply_outcome(c, r, approved, reason=""):
    k, sid = r["kind"], r["subject_id"]
    if k == "QUOTE":
        q = row(c, "SELECT * FROM quotes WHERE id=?", (sid,))
        if not q or q["status"] != "PENDING_APPROVAL":
            return
        if approved:
            c.execute("UPDATE quotes SET status='OFFERED' WHERE id=?", (sid,))
            set_load_status(c, q["load_id"], "QUOTE_OFFERED", "Quote approved and sent", f"${q['total_cents']/100:,.2f}")
            notifications.notify(c, "quote_ready", q["load_id"], amount_cents=q["total_cents"])
        else:
            c.execute("UPDATE quotes SET status='REJECTED' WHERE id=?", (sid,))
            set_load_status(c, q["load_id"], "QUOTE_REJECTED", "Quote not approved", reason)
    elif k == "RATECON":
        rc = row(c, "SELECT * FROM rate_cons WHERE id=?", (sid,))
        if not rc or rc["status"] != "PENDING_APPROVAL":
            return
        if approved:
            _finalize_ratecon(c, rc)
        else:
            c.execute("UPDATE rate_cons SET status='VOID' WHERE id=?", (sid,))
            c.execute("UPDATE tenders SET status='CANCELLED' WHERE id=?", (rc["tender_id"],))
            set_load_status(c, rc["load_id"], "CANCELLED", "Rate confirmation not approved", reason)
    elif k == "ASSIGNMENT":
        a = row(c, "SELECT * FROM assignments WHERE id=?", (sid,))
        if not a or a["status"] != "PENDING_APPROVAL":
            return
        if approved:
            c.execute("UPDATE assignments SET status='ACTIVE' WHERE id=?", (sid,))
            set_load_status(c, a["load_id"], "DISPATCHED", "Dispatch approved", f"truck_id={a['truck_id']}")
            _notify_dispatched(c, a)
        else:
            c.execute("UPDATE assignments SET status='CANCELLED' WHERE id=?", (sid,))
            set_load_status(c, a["load_id"], "BOOKED", "Dispatch not approved", reason)
    elif k == "INVOICE":
        inv = row(c, "SELECT * FROM invoices WHERE id=?", (sid,))
        if not inv or inv["status"] != "PENDING_APPROVAL":
            return
        if approved:
            c.execute("UPDATE invoices SET status='ISSUED' WHERE id=?", (sid,))
            set_load_status(c, inv["load_id"], "INVOICED", "Invoice approved and issued", inv["invoice_no"])
        else:
            c.execute("UPDATE invoices SET status='VOID' WHERE id=?", (sid,))
            add_event(c, inv["load_id"], "Invoice not approved", reason)
    elif k == "PAYMENT":
        p = row(c, "SELECT * FROM payments WHERE id=?", (sid,))
        if not p or p["status"] != "PENDING_APPROVAL":
            return
        if approved:
            _complete_payment(c, p)
        else:
            c.execute("UPDATE payments SET status='REJECTED' WHERE id=?", (sid,))


# ---------------------------------------------------------------- shippers / auth
def signup_shipper(c, company, name, email, password):
    email = (email or "").strip().lower()
    if not company.strip() or not name.strip() or "@" not in email or len(password or "") < 6:
        raise ValueError("Company, name, a valid email and a password of 6+ characters are required")
    if row(c, "SELECT 1 FROM users WHERE email=?", (email,)):
        raise ValueError("That email is already registered")
    with tx(c):
        sid = c.execute("INSERT INTO shippers(legal_name,payment_terms,credit_status,created_at) VALUES(?,?,?,?)",
                        (company.strip(), "Net 30", "NEW", now_iso())).lastrowid
        uid = c.execute("INSERT INTO users(email,name,role,pw_hash,shipper_id,created_at) VALUES(?,?,?,?,?,?)",
                        (email, name.strip(), "shipper", hash_pw(password), sid, now_iso())).lastrowid
        audit.log(c, f"shipper:{email}", "shipper.signup", "shipper", sid, payload={"company": company.strip()})
    return uid, sid


def authenticate(c, email, password):
    u = row(c, "SELECT * FROM users WHERE email=?", ((email or "").strip().lower(),))
    return u if u and verify_pw(password or "", u["pw_hash"]) else None


# ---------------------------------------------------------------- loads & quotes
def parse_load_form(f: dict, c=None) -> dict:
    def num(key, label, required=False, minimum=0.0):
        v = (f.get(key) or "").strip()
        if not v:
            if required:
                raise ValueError(f"{label} is required")
            return None
        try:
            x = float(v)
        except ValueError:
            raise ValueError(f"{label} must be a number")
        if x < minimum or (required and x <= 0):
            raise ValueError(f"{label} must be greater than 0" if required else f"{label} can't be negative")
        return x

    try:
        o_label, olat, olng = geocoder.geocode(f.get("origin", ""), c)
        d_label, dlat, dlng = geocoder.geocode(f.get("destination", ""), c)
    except GeocodeError as e:
        raise ValueError(str(e))
    eq = (f.get("equipment_type") or "").strip()
    if not eq:
        raise ValueError("Pick an equipment type")
    if eq not in config.EQUIPMENT_TYPES:          # niche gate: anything that is not hotshot / partial flatbed / step deck
        raise ValueError(config.NICHE_MESSAGE)
    if not (f.get("commodity") or "").strip():
        raise ValueError("Commodity is required")
    if eq == "step_deck":
        w = num("weight_lbs", "Weight", required=True)
        if w > config.HOTSHOT_MAX_LBS:
            raise ValueError(config.STEP_DECK_MESSAGE.format(limit=config.HOTSHOT_MAX_LBS))
    ps, pe = parse_local_dt(f.get("pickup_start")), parse_local_dt(f.get("pickup_end"))
    ds, de = parse_local_dt(f.get("delivery_start")), parse_local_dt(f.get("delivery_end"))
    if pe < ps:
        raise ValueError("Pickup window end is before its start")
    if de < ds:
        raise ValueError("Delivery window end is before its start")
    if de < pe:
        raise ValueError("Delivery window must not end before the pickup window ends")
    acc = {}
    for code in ("tarp", "special_securement", "after_hours", "oversize_handling"):
        if f.get("acc_" + code):
            acc[code] = 1
    n_extra = int(num("acc_extra_stop", "Extra stops") or 0)
    if n_extra:
        acc["extra_stop"] = n_extra
    return {
        "origin_city": o_label, "origin_lat": olat, "origin_lng": olng,
        "dest_city": d_label, "dest_lat": dlat, "dest_lng": dlng,
        "pickup_start": ps.isoformat(timespec="minutes"), "pickup_end": pe.isoformat(timespec="minutes"),
        "delivery_start": ds.isoformat(timespec="minutes"), "delivery_end": de.isoformat(timespec="minutes"),
        "commodity": f["commodity"].strip(), "weight_lbs": int(num("weight_lbs", "Weight (lb)", required=True)),
        "length_ft": num("length_ft", "Length"), "width_ft": num("width_ft", "Width"), "height_ft": num("height_ft", "Height"),
        "equipment_type": eq, "accessorials_json": json.dumps(acc), "hazmat": 1 if f.get("hazmat") else 0,
        "notes": (f.get("notes") or "").strip(),
    }


def create_load(c, shipper_id, actor_user_id, actor, fields: dict) -> int:
    """Insert a load and immediately generate its first quote."""
    with tx(c):
        cols = list(fields)
        lid = c.execute(f"INSERT INTO loads({','.join(cols)},shipper_id,created_by,load_number,status,created_at) "
                        f"VALUES({','.join('?'*len(cols))},?,?,?,?,?)",
                        [fields[k] for k in cols] + [shipper_id, actor_user_id, f"tmp-{os.urandom(4).hex()}", "NEW", now_iso()]).lastrowid
        ln = f"EL-{1000 + lid}"
        c.execute("UPDATE loads SET load_number=? WHERE id=?", (ln, lid))
        add_event(c, lid, "Load created", actor)
        audit.log(c, actor, "load.created", "load", lid, payload={"load_number": ln})
    request_quote(c, lid, "system:quote-engine")      # separate transaction: may wait on the (throttled) road-distance lookup
    return lid


def reference_deadhead_point(c):
    t = row(c, "SELECT id FROM trucks WHERE active=1 AND is_demo=0 ORDER BY id LIMIT 1") or row(c, "SELECT id FROM trucks ORDER BY id LIMIT 1")
    if not t:
        return None
    s = eld.latest_state(c, t["id"])
    return (s["lat"], s["lng"]) if s else None


def request_quote(c, load_id, proposed_by="system:quote-engine"):
    """Compute a quote from the rate model and push it through the approval gate."""
    L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
    model = rate_model(c)
    dist = lambda a, b: routing.road_miles(a, b, model["road_factor"], c)       # OSRM (cached) -> haversine fallback
    qd = quoting.compute_quote((L["origin_lat"], L["origin_lng"]), (L["dest_lat"], L["dest_lng"]), L["equipment_type"],
                               json.loads(L["accessorials_json"] or "{}"), reference_deadhead_point(c), model, dist)
    with tx(c):
        ver = (row(c, "SELECT MAX(version) v FROM quotes WHERE load_id=?", (load_id,))["v"] or 0) + 1
        c.execute("UPDATE quotes SET status='SUPERSEDED' WHERE load_id=? AND status IN ('OFFERED','PENDING_APPROVAL')", (load_id,))
        valid = (now() + timedelta(hours=model["quote_valid_hours"])).isoformat(timespec="minutes")
        qid = c.execute("""INSERT INTO quotes(load_id,version,miles_loaded,miles_deadhead,breakdown_json,total_cents,est_cost_cents,
                           margin_pct,valid_until,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (load_id, ver, qd["miles_loaded"], qd["miles_deadhead"], json.dumps(qd), qd["total_cents"],
                         qd["est_cost_cents"], qd["margin_pct"], valid, "PENDING_APPROVAL", now_iso())).lastrowid
        c.execute("UPDATE loads SET miles=?, revenue_cents=?, cost_cents=? WHERE id=?",
                  (qd["miles_loaded"], qd["total_cents"], qd["est_cost_cents"], load_id))
        hitl = [f"out-of-profile/hazmat: {x}" for x in dispatch.out_of_profile(L, dispatch_cfg(c))]
        d, rid = _gate(c, "QUOTE", "quote", qid, qd["total_cents"],
                       f"Quote v{ver} for {L['load_number']} {L['origin_city']} -> {L['dest_city']}: ${qd['total']:,.2f}",
                       proposed_by, hitl)
        if d.needs_approval:
            c.execute("UPDATE quotes SET approval_request_id=? WHERE id=?", (rid, qid))
            set_load_status(c, load_id, "QUOTE_PENDING_APPROVAL", "Quote created - awaiting Eagle approval", f"approval #{rid}")
        else:
            c.execute("UPDATE quotes SET status='OFFERED', auto_approved=1 WHERE id=?", (qid,))
            set_load_status(c, load_id, "QUOTE_OFFERED", "Instant quote sent", f"${qd['total']:,.2f} (auto-approved, under threshold)")
            notifications.notify(c, "quote_ready", load_id, amount_cents=qd["total_cents"])
    return qid


def decline_quote(c, quote_id, actor):
    with tx(c):
        q = row(c, "SELECT * FROM quotes WHERE id=?", (quote_id,))
        if not q or q["status"] != "OFFERED":
            raise ValueError("This quote can't be declined right now")
        c.execute("UPDATE quotes SET status='DECLINED' WHERE id=?", (quote_id,))
        set_load_status(c, q["load_id"], "QUOTE_DECLINED", "Shipper declined quote")
        audit.log(c, actor, "quote.declined", "quote", quote_id, q["total_cents"])


def accept_quote(c, quote_id, actor):
    """Shipper accepts -> Tender -> Rate confirmation (gated)."""
    with tx(c):
        q = row(c, "SELECT * FROM quotes WHERE id=?", (quote_id,))
        if not q or q["status"] != "OFFERED":
            raise ValueError("This quote can't be accepted right now")
        if q["valid_until"] < now().isoformat(timespec="minutes"):
            c.execute("UPDATE quotes SET status='EXPIRED' WHERE id=?", (quote_id,))
            raise ValueError("This quote has expired - request a new one")
        L = row(c, "SELECT * FROM loads WHERE id=?", (q["load_id"],))
        mode = operating_mode(c)
        carrier = carrier_of_record(c, mode)
        c.execute("UPDATE quotes SET status='ACCEPTED' WHERE id=?", (quote_id,))
        tid = c.execute("""INSERT INTO tenders(quote_id,load_id,operating_mode,carrier_of_record_id,total_cents,status,expires_at,created_at)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (quote_id, L["id"], mode, carrier["id"], q["total_cents"], "RATECON_PENDING", None, now_iso())).lastrowid
        c.execute("UPDATE loads SET operating_mode_at_booking=?, carrier_of_record_id=? WHERE id=?", (mode, carrier["id"], L["id"]))
        audit.log(c, actor, "quote.accepted", "quote", quote_id, q["total_cents"], payload={"tender_id": tid, "mode": mode})
        add_event(c, L["id"], "Quote accepted -> tender created", f"mode={mode}, carrier of record={carrier['legal_name']}")
        issue_ratecon(c, tid, "system:tender-engine")
    return tid


def ratecon_warnings(c, mode):
    w = []
    if mode == "LEASED_ON":
        bt = carrier_of_record(c, mode)
        if not get_setting(c, "bt_written_authority", False):
            w.append("DRAFT: under the lease Big Transport is the carrier of record and issues the rate con. Eagle may issue this "
                     "under BT's name only with BT's written authority (not yet on file). BT must review before it is sent.")
        if bt and not (bt["usdot"] and bt["mc"]):
            w.append("Big Transport's USDOT/MC numbers have not been entered yet.")
    else:
        e = carrier_of_record(c, mode)
        if not e or e["authority_status"] != "GRANTED":
            w.append("TEST ONLY: Eagle's own operating authority has not been granted, so Eagle cannot lawfully issue this yet.")
    return w


def issue_ratecon(c, tender_id, proposed_by="system:tender-engine"):
    with tx(c):
        t = row(c, "SELECT * FROM tenders WHERE id=?", (tender_id,))
        L = row(c, "SELECT * FROM loads WHERE id=?", (t["load_id"],))
        q = row(c, "SELECT * FROM quotes WHERE id=?", (t["quote_id"],))
        n = (row(c, "SELECT COUNT(*) n FROM rate_cons WHERE load_id=?", (L["id"],))["n"]) + 1
        rc_no = f"RC-{L['load_number']}" + (f"-{n}" if n > 1 else "")
        warns = ratecon_warnings(c, t["operating_mode"])
        rcid = c.execute("""INSERT INTO rate_cons(tender_id,load_id,rc_number,issuer_carrier_id,total_cents,status,warnings_json,created_at)
                            VALUES(?,?,?,?,?,?,?,?)""",
                         (tender_id, L["id"], rc_no, t["carrier_of_record_id"], t["total_cents"], "PENDING_APPROVAL",
                          json.dumps(warns), now_iso())).lastrowid
        hitl = [f"out-of-profile/hazmat: {x}" for x in dispatch.out_of_profile(L, dispatch_cfg(c))]
        d, rid = _gate(c, "RATECON", "rate_con", rcid, t["total_cents"],
                       f"Rate con {rc_no} issued under {carrier_name(c, t['carrier_of_record_id'])} ({t['operating_mode']}): ${t['total_cents']/100:,.2f}",
                       proposed_by, hitl)
        if d.needs_approval:
            c.execute("UPDATE rate_cons SET approval_request_id=? WHERE id=?", (rid, rcid))
            set_load_status(c, L["id"], "RATECON_PENDING_APPROVAL", "Rate confirmation awaiting Eagle approval", f"approval #{rid}")
            c.execute("UPDATE tenders SET status='RATECON_PENDING_APPROVAL' WHERE id=?", (tender_id,))
        else:
            c.execute("UPDATE rate_cons SET auto_approved=1 WHERE id=?", (rcid,))
            _finalize_ratecon(c, row(c, "SELECT * FROM rate_cons WHERE id=?", (rcid,)))
    return rcid


def carrier_name(c, cid):
    r = row(c, "SELECT legal_name FROM carriers WHERE id=?", (cid,))
    return r["legal_name"] if r else "?"


def ratecon_context(c, rc, truck_desc=None):
    L = row(c, "SELECT * FROM loads WHERE id=?", (rc["load_id"],))
    t = row(c, "SELECT * FROM tenders WHERE id=?", (rc["tender_id"],))
    q = row(c, "SELECT * FROM quotes WHERE id=?", (t["quote_id"],))
    issuer = row(c, "SELECT * FROM carriers WHERE id=?", (rc["issuer_carrier_id"],))
    shipper = row(c, "SELECT * FROM shippers WHERE id=?", (L["shipper_id"],))
    return ratecon.build_context(L, json.loads(q["breakdown_json"]), rc["rc_number"], issuer, shipper, t["operating_mode"],
                                 json.loads(rc["warnings_json"] or "[]"), rc["total_cents"], truck_desc)


def _finalize_ratecon(c, rc):
    ctx = ratecon_context(c, rc)
    html = ratecon.render_html(ctx)
    c.execute("UPDATE rate_cons SET status='ISSUED', html=?, terms_hash=?, issued_at=? WHERE id=?",
              (html, ratecon.terms_hash(ctx), now_iso(), rc["id"]))
    c.execute("UPDATE tenders SET status='RATECON_ISSUED' WHERE id=?", (rc["tender_id"],))
    set_load_status(c, rc["load_id"], "BOOKED", "Rate confirmation issued", rc["rc_number"])
    notifications.notify(c, "booked", rc["load_id"], rc_number=rc["rc_number"])
    audit.log(c, "system:tender-engine", "ratecon.issued", "rate_con", rc["id"], rc["total_cents"], None,
              bool(rc.get("auto_approved")), {"rc_number": rc["rc_number"], "issuer_carrier_id": rc["issuer_carrier_id"]})


# ---------------------------------------------------------------- fleet / dispatch
def active_assignments(c, truck_id):
    return rows(c, """SELECT a.*, l.load_number, l.dest_lat, l.dest_lng, l.dest_city, l.delivery_end, l.miles, l.status AS load_status
                      FROM assignments a JOIN loads l ON l.id=a.load_id
                      WHERE a.truck_id=? AND a.status IN ('ACTIVE','PENDING_APPROVAL') AND l.status NOT IN ('DELIVERED','INVOICED','PAID','CANCELLED')
                      ORDER BY l.delivery_end""", (truck_id,))


def truck_states(c, at=None):
    at = at or now()
    cfg = dispatch.config.DEFAULT_DISPATCH_MODEL | dispatch_cfg(c)
    out = []
    for t in rows(c, "SELECT * FROM trucks WHERE active=1 ORDER BY id"):
        s = eld.latest_state(c, t["id"])
        if not s:
            continue
        hos = dispatch.Hos(s["drive_rem_h"], s["shift_rem_h"], s["cycle_rem_h"])
        lat, lng, avail, note = s["lat"], s["lng"], at, ""
        busy = active_assignments(c, t["id"])
        if busy:
            last = busy[-1]
            avail = max(at, datetime.fromisoformat(last["delivery_end"]))
            lat, lng = last["dest_lat"], last["dest_lng"]
            used = (last["miles"] or 0) / cfg["avg_speed_mph"]
            hos = dispatch.Hos(11.0, 14.0, max(0.0, hos.cycle_rem_h - used))
            note = f"after {last['load_number']} (assumes 10-hr reset)"
        out.append((t, dispatch.TruckState(t["id"], t["unit_no"], lat, lng, hos, avail, json.loads(t["equipment_json"]),
                                           t["deck_length_ft"], t["capacity_lbs"], t["operating_mode"], note), s))
    return out


_explain_cache: dict = {}


def explain(load, cand, ranked):
    fb = dispatch.rule_explanation(load, cand, ranked)
    if not llm.available():
        return fb, "rules"
    key = (load["id"], cand["truck_id"], cand["score"], cand["eta_pickup"])
    if key not in _explain_cache:
        _explain_cache[key] = llm.explain(load, cand, fb)
    return _explain_cache[key]


def dispatch_board(c, at=None):
    at = at or now()
    states = truck_states(c, at)
    ts = [s for _, s, _ in states]
    cfg, rf = dispatch_cfg(c), rate_model(c)["road_factor"]
    board = []
    for L in rows(c, "SELECT * FROM loads WHERE status='BOOKED' ORDER BY pickup_start"):
        ranked = dispatch.rank_trucks(ts, L, at, cfg, rf)
        best = ranked[0] if ranked else None
        text, src = explain(L, best, ranked) if best else ("No active trucks.", "rules")
        board.append({"load": L, "ranked": ranked, "best": best, "explanation": text, "explanation_source": src,
                      "oop": dispatch.out_of_profile(L, cfg), "shipper": row(c, "SELECT legal_name FROM shippers WHERE id=?", (L["shipper_id"],))["legal_name"]})
    return board, states


class _Blocked(ValueError):
    def __init__(self, msg, payload):
        super().__init__(msg)
        self.payload = payload


def assign_load(c, load_id, truck_id, actor="staff:jeremy"):
    """Server-side re-score, hard-block infeasible (logged), then gate by the exposure ($ of the rate con)."""
    try:
        return _assign_load(c, load_id, truck_id, actor)
    except _Blocked as e:             # the transaction rolled back; record the refusal itself
        audit.log(c, actor, "dispatch.blocked_infeasible", "load", load_id, None, "BLOCKED", False, e.payload)
        raise ValueError(str(e))


def _assign_load(c, load_id, truck_id, actor):
    with tx(c):
        L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
        if not L or L["status"] != "BOOKED":
            raise ValueError("Load must be BOOKED (rate con issued) and unassigned")
        at = now()
        states = [s for _, s, _ in truck_states(c, at)]
        ranked = dispatch.rank_trucks(states, L, at, dispatch_cfg(c), rate_model(c)["road_factor"])
        cand = next((r for r in ranked if r["truck_id"] == truck_id), None)
        if not cand:
            raise ValueError("Unknown or inactive truck")
        if not cand["feasible"]:
            raise _Blocked("Cannot assign: " + " | ".join(cand["fail_reasons"]), {"truck_id": truck_id, "reasons": cand["fail_reasons"]})
        text, src = explain(L, cand, ranked)
        mode = L["operating_mode_at_booking"]
        hitl = [f"out-of-profile/hazmat: {x}" for x in dispatch.out_of_profile(L, dispatch_cfg(c))]
        if cand["operating_mode"] != mode:
            hitl.append(f"truck is in {cand['operating_mode']} but load was booked as {mode} (carrier of record would change)")
        drv = row(c, "SELECT id FROM drivers WHERE truck_id=? LIMIT 1", (truck_id,))
        ack_req = 1 if (mode == "LEASED_ON" and get_setting(c, "carrier_ack_required", True)) else 0
        aid = c.execute("""INSERT INTO assignments(load_id,truck_id,driver_id,status,exposure_cents,score,score_json,ai_rationale,rationale_source,
                           carrier_ack_required,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (load_id, truck_id, drv["id"] if drv else None, "PENDING_APPROVAL", L["revenue_cents"], cand["score"],
                         json.dumps(cand), text, src, ack_req, now_iso())).lastrowid
        d, rid = _gate(c, "ASSIGNMENT", "assignment", aid, L["revenue_cents"],
                       f"Dispatch {L['load_number']} to {cand['unit_no']} (score {cand['score']:.0f}) exposure ${L['revenue_cents']/100:,.2f}",
                       f"agent:dispatch-ai:{src}", hitl)
        if d.needs_approval:
            c.execute("UPDATE assignments SET approval_request_id=? WHERE id=?", (rid, aid))
            set_load_status(c, load_id, "DISPATCH_PENDING_APPROVAL", "Dispatch recommendation awaiting Eagle approval", f"{cand['unit_no']}, approval #{rid}")
        else:
            c.execute("UPDATE assignments SET status='ACTIVE', auto_approved=1 WHERE id=?", (aid,))
            set_load_status(c, load_id, "DISPATCHED", "Dispatched (auto-approved, under threshold)", cand["unit_no"])
            _notify_dispatched(c, row(c, "SELECT * FROM assignments WHERE id=?", (aid,)))
    return aid


def carrier_ack(c, assignment_id, actor="staff:jeremy"):
    with tx(c):
        a = row(c, "SELECT * FROM assignments WHERE id=?", (assignment_id,))
        if not a:
            raise ValueError("No such assignment")
        c.execute("UPDATE assignments SET carrier_ack_at=? WHERE id=?", (now_iso(), assignment_id))
        add_event(c, a["load_id"], "Big Transport acknowledged dispatch")
        audit.log(c, actor, "assignment.carrier_ack", "assignment", assignment_id)


def _notify_dispatched(c, a):
    L = row(c, "SELECT * FROM loads WHERE id=?", (a["load_id"],))
    t = row(c, "SELECT unit_no FROM trucks WHERE id=?", (a["truck_id"],))
    notifications.notify(c, "dispatched", a["load_id"], unit_no=t["unit_no"], driver_id=a["driver_id"],
                         pickup=_fmt(L["pickup_start"]))


def _fmt(iso):
    return datetime.fromisoformat(iso).strftime("%a %b %d %H:%M") if iso else ""


def advance_load(c, load_id, new_status, actor="staff:jeremy"):
    """Staff shortcut for the two physical events. Delivery now REQUIRES a POD on file (no POD, no invoice)."""
    L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
    if new_status == "IN_TRANSIT" and L["status"] == "DISPATCHED":
        return mark_picked_up(c, load_id, actor)
    if new_status == "DELIVERED" and L["status"] in ("DISPATCHED", "IN_TRANSIT"):
        if not row(c, "SELECT 1 FROM documents WHERE load_id=? AND doc_type='POD'", (load_id,)):
            raise ValueError("Upload the POD (photo or PDF) to complete delivery - the invoice unlocks after it")
        return mark_delivered(c, load_id, actor)
    raise ValueError(f"Can't move {L['status']} -> {new_status}")


def mark_picked_up(c, load_id, actor):
    with tx(c):
        L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
        if L["status"] != "DISPATCHED":
            return False
        c.execute("UPDATE loads SET driver_status='LOADED' WHERE id=? AND (driver_status IS NULL OR driver_status IN ('ENROUTE_PICKUP','AT_PICKUP'))", (load_id,))
        set_load_status(c, load_id, "IN_TRANSIT", "Picked up - in transit")
        audit.log(c, actor, "load.in_transit", "load", load_id)
        notifications.notify(c, "picked_up", load_id)
    return True


def mark_delivered(c, load_id, actor):
    """Only reachable with a POD on file. Creates the invoice (which still obeys the $1k approval rule)."""
    with tx(c):
        L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
        if L["status"] == "DISPATCHED":
            mark_picked_up(c, load_id, actor)
        elif L["status"] != "IN_TRANSIT":
            return False
        c.execute("UPDATE loads SET driver_status='DELIVERED' WHERE id=?", (load_id,))
        set_load_status(c, load_id, "DELIVERED", "Delivered (POD received)")
        audit.log(c, actor, "load.delivered", "load", load_id)
        notifications.notify(c, "delivered", load_id)
        create_invoice(c, load_id)
    return True


# ---------------------------------------------------------------- BOL / POD documents
def upload_document(c, load_id, doc_type, filename, data: bytes, actor, driver_id=None):
    """Attach a BOL (pickup) or POD (delivery). BOL on a DISPATCHED load = picked up; POD = delivered + invoice."""
    doc_type = (doc_type or "").upper()
    if doc_type not in documents.DOC_TYPES:
        raise ValueError("Document type must be BOL or POD")
    L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
    if not L:
        raise ValueError("No such load")
    if L["status"] not in ("DISPATCHED", "IN_TRANSIT", "DELIVERED", "INVOICED", "PAID"):
        raise ValueError("This load hasn't been dispatched yet - documents can be added once a truck is assigned and approved")
    if doc_type == "POD" and L["status"] == "DISPATCHED" and not row(c, "SELECT 1 FROM documents WHERE load_id=? AND doc_type='BOL'", (load_id,)):
        pass          # allowed: the driver may forget the BOL; mark_delivered still records the pickup
    try:
        info = documents.store(data, filename)
    except documents.UploadError as e:
        raise ValueError(str(e))
    try:
        with tx(c):
            did = c.execute("""INSERT INTO documents(load_id,doc_type,filename,stored_name,thumb_name,mime,size_bytes,sha256,uploaded_by,uploaded_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?)""",
                            (load_id, doc_type, info["filename"], info["stored_name"], info["thumb_name"], info["mime"],
                             info["size_bytes"], info["sha256"], actor, now_iso())).lastrowid
            add_event(c, load_id, f"{doc_type} uploaded", f"{info['filename']} ({info['size_bytes']//1024} KB) by {actor}")
            audit.log(c, actor, f"document.uploaded.{doc_type.lower()}", "load", load_id, None, None, False,
                      {"document_id": did, "sha256": info["sha256"], "mime": info["mime"], "bytes": info["size_bytes"]})
            if doc_type == "BOL":
                mark_picked_up(c, load_id, actor)
            else:
                mark_delivered(c, load_id, actor)
    except BaseException:
        documents.remove(info)
        raise
    return did


DRIVER_FLOW = ["ENROUTE_PICKUP", "AT_PICKUP", "LOADED", "ENROUTE_DELIVERY", "DELIVERED"]
DRIVER_LABELS = {"ENROUTE_PICKUP": "En route to pickup", "AT_PICKUP": "At pickup", "LOADED": "Loaded",
                 "ENROUTE_DELIVERY": "En route to delivery", "DELIVERED": "Delivered"}


def set_driver_status(c, load_id, new, actor):
    if new not in DRIVER_FLOW:
        raise ValueError("Unknown status")
    L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
    if not L or L["status"] not in ("DISPATCHED", "IN_TRANSIT"):
        raise ValueError("This load isn't active")
    cur = L["driver_status"]
    if cur and DRIVER_FLOW.index(new) <= DRIVER_FLOW.index(cur):
        raise ValueError(f"Already past '{DRIVER_LABELS[new]}'")
    if new == "LOADED":
        if not row(c, "SELECT 1 FROM documents WHERE load_id=? AND doc_type='BOL'", (load_id,)):
            raise ValueError("Take or upload the BOL first - uploading it marks you loaded")
    if new == "ENROUTE_DELIVERY" and not cur == "LOADED" and L["status"] != "IN_TRANSIT":
        raise ValueError("Mark 'Loaded' (with the BOL) before heading to delivery")
    if new == "DELIVERED":
        if not row(c, "SELECT 1 FROM documents WHERE load_id=? AND doc_type='POD'", (load_id,)):
            raise ValueError("Take or upload the POD to finish - uploading it marks the load delivered")
        return mark_delivered(c, load_id, actor)
    with tx(c):
        c.execute("UPDATE loads SET driver_status=? WHERE id=?", (new, load_id))
        add_event(c, load_id, f"Driver: {DRIVER_LABELS[new]}", actor)
        audit.log(c, actor, f"driver.status.{new.lower()}", "load", load_id)
        if new == "LOADED":
            mark_picked_up(c, load_id, actor)


DVIR_ITEMS = [("brakes", "Service brakes & parking brake"), ("steering", "Steering"), ("lights", "Headlights, brake & turn lights"),
              ("tires", "Tires, wheels & lug nuts"), ("hitch", "Gooseneck hitch / coupling & safety chains"),
              ("trailer", "Trailer lights, brakes & breakaway"), ("securement", "Straps, chains & load-securement gear"),
              ("mirrors", "Mirrors & windshield"), ("horn_wipers", "Horn & wipers"), ("leaks", "No fluid leaks"),
              ("emergency", "Triangles, fire extinguisher & first-aid"), ("docs", "Registration, insurance & ELD instructions")]


def submit_dvir(c, truck_id, driver_id, load_id, results: dict, notes, actor):
    keys = [k for k, _ in DVIR_ITEMS]
    missing = [k for k in keys if results.get(k) not in ("ok", "defect")]
    if missing:
        raise ValueError(f"Mark every item OK or Defect ({len(missing)} left)")
    defects = [dict(DVIR_ITEMS)[k] for k in keys if results[k] == "defect"]
    if defects and not (notes or "").strip():
        raise ValueError("Describe the defect(s) in the notes")
    with tx(c):
        rid = c.execute("INSERT INTO dvir_reports(truck_id,driver_id,load_id,kind,items_json,notes,defects,ts) VALUES(?,?,?,?,?,?,?,?)",
                        (truck_id, driver_id, load_id, "PRE_TRIP", json.dumps({k: results[k] for k in keys}), (notes or "").strip(),
                         len(defects), now_iso())).lastrowid
        audit.log(c, actor, "dvir.submitted", "truck", truck_id, None, None, False, {"dvir_id": rid, "defects": defects})
        if load_id:
            add_event(c, load_id, "Pre-trip DVIR " + ("with defects" if defects else "OK"), actor)
        if defects:
            t = row(c, "SELECT unit_no FROM trucks WHERE id=?", (truck_id,))
            notifications.notify(c, "dvir_defect", None, unit_no=t["unit_no"], defects=len(defects), detail="; ".join(defects))
    return rid


def driver_loads(c, driver_id):
    """Active (approved) loads for this driver's truck, soonest pickup first."""
    d = row(c, "SELECT * FROM drivers WHERE id=?", (driver_id,))
    if not d:
        return []
    return rows(c, """SELECT l.*, a.id AS assignment_id, a.carrier_ack_required, a.carrier_ack_at FROM assignments a JOIN loads l ON l.id=a.load_id
                      WHERE a.truck_id=? AND a.status='ACTIVE' AND l.status IN ('DISPATCHED','IN_TRANSIT') ORDER BY l.pickup_start""", (d["truck_id"],))


def load_documents(c, load_id):
    return rows(c, "SELECT * FROM documents WHERE load_id=? ORDER BY id", (load_id,))


def load_map(c, L):
    """Points/lines for the Leaflet map on a load."""
    pts = [{"lat": L["origin_lat"], "lng": L["origin_lng"], "label": f"Pickup: {L['origin_city']}", "kind": "origin"},
           {"lat": L["dest_lat"], "lng": L["dest_lng"], "label": f"Delivery: {L['dest_city']}", "kind": "dest"}]
    a = row(c, "SELECT truck_id FROM assignments WHERE load_id=? AND status IN ('ACTIVE','PENDING_APPROVAL') ORDER BY id DESC LIMIT 1", (L["id"],))
    if a:
        s = eld.latest_state(c, a["truck_id"])
        t = row(c, "SELECT unit_no FROM trucks WHERE id=?", (a["truck_id"],))
        if s:
            pts.append({"lat": s["lat"], "lng": s["lng"], "label": f"{t['unit_no']} (ELD)", "kind": "truck"})
    return {"points": pts, "lines": [{"a": [L["origin_lat"], L["origin_lng"]], "b": [L["dest_lat"], L["dest_lng"]], "label": L["load_number"]}]}


def create_invoice(c, load_id):
    L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
    shipper = row(c, "SELECT * FROM shippers WHERE id=?", (L["shipper_id"],))
    mode = L["operating_mode_at_booking"] or operating_mode(c)
    pct = get_setting(c, "lease_settlement_pct", 0.80)
    settlement = int(round(L["revenue_cents"] * pct)) if mode == "LEASED_ON" else None
    iid = c.execute("""INSERT INTO invoices(invoice_no,kind,load_id,issuer_carrier_id,bill_to,total_cents,settlement_expected_cents,status,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (f"INV-{L['load_number']}", "SHIPPER_INVOICE", load_id, L["carrier_of_record_id"], shipper["legal_name"],
                     L["revenue_cents"], settlement, "PENDING_APPROVAL", now_iso())).lastrowid
    d, rid = _gate(c, "INVOICE", "invoice", iid, L["revenue_cents"],
                   f"Invoice INV-{L['load_number']} to {shipper['legal_name']} under {carrier_name(c, L['carrier_of_record_id'])}: ${L['revenue_cents']/100:,.2f}",
                   "system:invoicing")
    if d.needs_approval:
        c.execute("UPDATE invoices SET approval_request_id=? WHERE id=?", (rid, iid))
        add_event(c, load_id, "Invoice awaiting Eagle approval", f"approval #{rid}")
    else:
        c.execute("UPDATE invoices SET status='ISSUED', auto_approved=1 WHERE id=?", (iid,))
        set_load_status(c, load_id, "INVOICED", "Invoice issued (auto-approved)")
    return iid


def record_payment(c, direction, counterparty, amount_dollars, method="ACH", memo="", invoice_id=None, actor="staff:jeremy"):
    if direction not in ("IN", "OUT"):
        raise ValueError("Direction must be IN or OUT")
    amt = quoting.cents(float(amount_dollars))
    if amt <= 0:
        raise ValueError("Amount must be positive")
    if not (counterparty or "").strip():
        raise ValueError("Counterparty is required")
    with tx(c):
        pid = c.execute("""INSERT INTO payments(direction,invoice_id,counterparty,method,amount_cents,memo,status,created_at)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (direction, invoice_id, counterparty.strip(), method, amt, memo, "PENDING_APPROVAL", now_iso())).lastrowid
        d, rid = _gate(c, "PAYMENT", "payment", pid, amt,
                       f"Payment {direction} ${amt/100:,.2f} {'to' if direction=='OUT' else 'from'} {counterparty.strip()} ({memo or method})",
                       actor if actor.startswith("agent") else f"staff-entry:{actor}")
        if d.needs_approval:
            c.execute("UPDATE payments SET approval_request_id=? WHERE id=?", (rid, pid))
        else:
            c.execute("UPDATE payments SET auto_approved=1 WHERE id=?", (pid,))
            _complete_payment(c, row(c, "SELECT * FROM payments WHERE id=?", (pid,)))
    return pid


def _complete_payment(c, p):
    c.execute("UPDATE payments SET status='COMPLETED' WHERE id=?", (p["id"],))
    audit.log(c, "system:payments", "payment.completed", "payment", p["id"], p["amount_cents"], None, bool(p.get("auto_approved")),
              {"direction": p["direction"], "counterparty": p["counterparty"], "note": "prototype: recorded only, no money moved"})
    if p["invoice_id"] and p["direction"] == "IN":
        inv = row(c, "SELECT * FROM invoices WHERE id=?", (p["invoice_id"],))
        paid = row(c, "SELECT COALESCE(SUM(amount_cents),0) s FROM payments WHERE invoice_id=? AND direction='IN' AND status='COMPLETED'", (inv["id"],))["s"]
        if inv and inv["status"] == "ISSUED" and paid >= inv["total_cents"]:
            c.execute("UPDATE invoices SET status='PAID' WHERE id=?", (inv["id"],))
            set_load_status(c, inv["load_id"], "PAID", "Invoice paid in full")


def switch_mode(c, mode, actor="staff:jeremy"):
    if mode not in ("LEASED_ON", "OWN_AUTHORITY"):
        raise ValueError("Unknown mode")
    with tx(c):
        old = operating_mode(c)
        set_setting(c, "operating_mode", mode)
        c.execute("UPDATE trucks SET operating_mode=?, carrier_id=? WHERE is_demo=0", (mode, carrier_of_record(c, mode)["id"]))
        audit.log(c, actor, "operating_mode.changed", "settings", None, None, "ALWAYS_HUMAN", False,
                  {"from": old, "to": mode, "note": "changes carrier of record for NEW tenders; existing rate cons unchanged"})
