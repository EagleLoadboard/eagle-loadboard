import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import audit, config, db, documents, eld, geo, listing, llm, notifications, policy, quoting, ratecon, seed, workflow as wf
from .db import row, rows

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


def _money(cents):
    return f"${(cents or 0)/100:,.2f}"


def _dt(s):
    if not s:
        return ""
    try:
        return datetime.fromisoformat(s).astimezone(wf.tz()).strftime("%a %b %d, %H:%M")
    except Exception:
        return s


templates.env.filters["money"] = _money
templates.env.filters["dt"] = _dt
templates.env.filters["status"] = lambda s: wf.STATUS_LABELS.get(s, s)
templates.env.filters["eq"] = lambda s: config.ALL_EQUIPMENT_LABELS.get(s, s)
templates.env.filters["fromjson"] = lambda s: json.loads(s) if s else {}
def _osm_view(lat, lng):
    return f"https://www.openstreetmap.org/?mlat={lat:.5f}&mlon={lng:.5f}#map=14/{lat:.5f}/{lng:.5f}"


def _osm_dir(lat1, lng1, lat2, lng2):
    return f"https://www.openstreetmap.org/directions?engine=fossgis_osrm_car&route={lat1:.5f}%2C{lng1:.5f}%3B{lat2:.5f}%2C{lng2:.5f}"


templates.env.globals.update(
    osm_view=_osm_view, osm_dir=_osm_dir,
    gmaps=lambda lat, lng: f"https://www.google.com/maps/dir/?api=1&destination={lat:.5f},{lng:.5f}",
    geo_uri=lambda lat, lng: f"geo:{lat:.5f},{lng:.5f}",
    driver_labels=wf.DRIVER_LABELS, driver_flow=wf.DRIVER_FLOW, dvir_items=wf.DVIR_ITEMS)
templates.env.filters["pct"] = lambda x: f"{x*100:.0f}%"

_poller = None


@asynccontextmanager
async def lifespan(app):
    global _poller
    import os
    os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
    c = db.connect()
    db.init_db(c)
    if config.SEED_DEMO and not row(c, "SELECT 1 FROM users LIMIT 1"):
        seed.seed(c)
    if config.SEED_DEMO and config.is_listing_only():
        listing.seed_listing_demo(c)
    if not config.SEED_DEMO and not row(c, "SELECT 1 FROM settings LIMIT 1"):
        seed_settings_only(c)
    listing.bootstrap_admin(c)
    c.close()
    if not config.DISABLE_POLLER and not config.is_listing_only():
        _poller = eld.Poller()
        _poller.start()
    yield
    if _poller:
        _poller.stop()


def seed_settings_only(c):
    """Production DB without demo data: default settings/policies only (no demo users, trucks or loads)."""
    with wf.tx(c):
        db.set_setting(c, "rate_model", config.DEFAULT_RATE_MODEL)
        db.set_setting(c, "dispatch_model", config.DEFAULT_DISPATCH_MODEL)
        db.set_setting(c, "operating_mode", "LEASED_ON")
        db.set_setting(c, "bt_written_authority", False)
        db.set_setting(c, "carrier_ack_required", True)
        policy.ensure_policies(c)


app = FastAPI(title="Eagle Load Board", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

# ------------------------------------------------------------------ BOARD_MODE gate
# listing_only: Eagle is a listing board, not a broker. Every route that quotes, books, tenders, issues rate cons,
# dispatches, invoices or moves money is switched off (404) so it can't be reached by accident. The code stays intact
# and comes back with BOARD_MODE=full_ops once authority is active.
LISTING_OPEN_EXACT = {"/", "/login", "/logout", "/signup", "/terms", "/healthz", "/api/health", "/carrier/signup",
                      "/robots.txt"}
LISTING_OPEN_PREFIX = ("/static/", "/shipper/listings", "/board", "/staff/listings", "/staff/audit", "/staff/outbox")
LISTING_REDIRECTS = {"/shipper": "/shipper/listings", "/staff": "/staff/listings"}
LISTING_ONLY_PATHS = ("/shipper/listings", "/board", "/staff/listings", "/carrier/signup")

GATED_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Not available</title><link rel="stylesheet" href="/static/style.css"></head><body><main><div class="card" style="max-width:640px;margin:40px auto">
<h1>Not available on this board</h1><p>{msg}</p><p><a class="btn" href="/">Back to the load board</a></p></div></main></body></html>"""


def path_allowed(path: str, mode: str) -> bool:
    if mode == "listing_only":
        return path in LISTING_OPEN_EXACT or path.startswith(LISTING_OPEN_PREFIX)
    return not path.startswith(LISTING_ONLY_PATHS)


async def board_mode_gate(request: Request, call_next):
    path, mode = request.url.path, config.board_mode()
    if mode == "listing_only" and path in LISTING_REDIRECTS:
        return RedirectResponse(LISTING_REDIRECTS[path], status_code=303)
    if not path_allowed(path, mode):
        msg = (config.LISTING_NOTICE + " Quoting, booking, rate confirmations, dispatch, invoicing and payments are turned off."
               if mode == "listing_only" else "The listing-board pages are only used in listing-only mode.")
        return HTMLResponse(GATED_HTML.format(msg=msg), status_code=404)
    resp = await call_next(request)
    if config.SECURE_COOKIES:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

app.add_middleware(BaseHTTPMiddleware, dispatch=board_mode_gate)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax", https_only=config.SECURE_COOKIES,
                   max_age=14 * 24 * 3600)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")


HOME = {"staff": "/staff", "shipper": "/shipper", "driver": "/driver", "carrier": "/board"}
LISTING_HOME = {"staff": "/staff/listings", "shipper": "/shipper/listings", "driver": "/", "carrier": "/board"}


def home_for(role):
    return (LISTING_HOME if config.is_listing_only() else HOME).get(role, "/")


class NeedLogin(Exception):
    pass


@app.exception_handler(NeedLogin)
async def _need_login(request, exc):
    return RedirectResponse("/login", status_code=303)


def get_db():
    c = db.connect()
    try:
        yield c
    finally:
        c.close()


def user_of(request, c):
    uid = request.session.get("uid")
    return row(c, "SELECT * FROM users WHERE id=?", (uid,)) if uid else None


def need(role):
    def dep(request: Request, c: sqlite3.Connection = Depends(get_db)):
        u = user_of(request, c)
        if not u or u["role"] != role:
            raise NeedLogin()
        return u
    return dep


def flash(request, msg, kind="ok"):
    request.session.setdefault("flash", []).append([kind, msg])


def render(request, c, name, status_code=200, **ctx):
    u = user_of(request, c)
    ctx.update(user=u, flashes=request.session.pop("flash", []), mode=wf.operating_mode(c),
               llm_on=llm.available(), tzname=config.TZ_NAME, equipment_types=config.EQUIPMENT_TYPES, other_equipment=config.OTHER_EQUIPMENT_LABEL,
               hotshot_max_lbs=config.HOTSHOT_MAX_LBS, niche_message=config.NICHE_MESSAGE,
               board_mode=config.board_mode(), listing_notice=config.LISTING_NOTICE,
               nav_pending=(row(c, "SELECT COUNT(*) n FROM approval_requests WHERE status='PENDING'")["n"]
                            if u and u["role"] == "staff" and not config.is_listing_only() else 0))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def back(request, default):
    return RedirectResponse(request.headers.get("referer") or default, status_code=303)


# ------------------------------------------------------------------ public / auth
@app.get("/", response_class=HTMLResponse)
def index(request: Request, c=Depends(get_db)):
    u = user_of(request, c)
    if u:
        return RedirectResponse(home_for(u["role"]), status_code=303)
    if config.is_listing_only():
        return render(request, c, "listing_index.html", teaser=listing.public_teaser(c),
                      open_count=row(c, "SELECT COUNT(*) n FROM listings WHERE status='OPEN'")["n"],
                      demo=config.SEED_DEMO, demo_pw=seed.DEMO_PASSWORD, staff_email=seed.STAFF_EMAIL,
                      shippers=[s[1] for s in seed.SHIPPERS], carrier_email=listing.DEMO_CARRIER_EMAIL)
    return render(request, c, "index.html", staff_email=seed.STAFF_EMAIL, demo_pw=seed.DEMO_PASSWORD,
                  shippers=[s[1] for s in seed.SHIPPERS], driver_email=seed.DRIVER_EMAIL)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, c=Depends(get_db)):
    return render(request, c, "login.html", demo=config.SEED_DEMO, carrier_email=listing.DEMO_CARRIER_EMAIL, staff_email=seed.STAFF_EMAIL, demo_pw=seed.DEMO_PASSWORD,
                  shippers=[s[1] for s in seed.SHIPPERS], driver_email=seed.DRIVER_EMAIL)


@app.post("/login")
def login(request: Request, email: str = Form(""), password: str = Form(""), c=Depends(get_db)):
    u = wf.authenticate(c, email, password)
    if not u:
        flash(request, "Wrong email or password", "err")
        return RedirectResponse("/login", status_code=303)
    request.session["uid"] = u["id"]
    audit.log(c, f"{u['role']}:{u['email']}", "auth.login", "user", u["id"])
    return RedirectResponse(home_for(u["role"]), status_code=303)


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request, c=Depends(get_db)):
    if config.is_listing_only():
        return render(request, c, "listing_signup_shipper.html", form={})
    return render(request, c, "signup.html")


@app.post("/signup")
def signup(request: Request, company: str = Form(""), name: str = Form(""), email: str = Form(""),
           password: str = Form(""), phone: str = Form(""), c=Depends(get_db)):
    if config.is_listing_only():
        try:
            uid = listing.signup_shipper(c, company, name, email, phone, password)
        except ValueError as e:
            return render(request, c, "listing_signup_shipper.html", status_code=400, error=str(e),
                          form={"company": company, "name": name, "email": email, "phone": phone})
        request.session["uid"] = uid
        flash(request, "Welcome! Your shipper account is ready. Post your first load below.")
        return RedirectResponse("/shipper/listings/new", status_code=303)
    try:
        uid, _ = wf.signup_shipper(c, company, name, email, password)
    except ValueError as e:
        flash(request, str(e), "err")
        return RedirectResponse("/signup", status_code=303)
    request.session["uid"] = uid
    flash(request, "Welcome! Your demo shipper account is ready.")
    return RedirectResponse("/shipper", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/api/health")
def health(c=Depends(get_db)):
    ok, n, bad = audit.verify(c)
    return {"ok": True, "audit_chain_ok": ok, "audit_entries": n, "llm": llm.available(), "mode": wf.operating_mode(c),
            "board_mode": config.board_mode()}


@app.get("/healthz")
def healthz():
    """Load-balancer health check: process up + DB answers. No auth, no secrets."""
    try:
        c = db.connect()
        try:
            c.execute("SELECT 1").fetchone()
        finally:
            c.close()
    except Exception as e:
        return Response(json.dumps({"status": "error", "db": type(e).__name__}), status_code=503, media_type="application/json")
    return {"status": "ok", "board_mode": config.board_mode(), "db": "ok"}


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /board\nDisallow: /shipper\nDisallow: /staff\n", media_type="text/plain")


@app.get("/terms", response_class=HTMLResponse)
def terms(request: Request, c=Depends(get_db)):
    return render(request, c, "listing_terms.html")


# ------------------------------------------------------------------ listing board (BOARD_MODE=listing_only)
def _listing_form_ctx(u):
    return {"contact_name": u["name"], "contact_phone": u.get("phone") or "", "contact_email": u["email"]}


@app.get("/shipper/listings", response_class=HTMLResponse)
def shipper_listings(request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    mine = rows(c, "SELECT * FROM listings WHERE shipper_user_id=? ORDER BY id DESC", (u["id"],))
    views = {r["listing_id"]: r["n"] for r in rows(c, """SELECT listing_id, COUNT(DISTINCT carrier_user_id) n FROM listing_contact_views
                                                          GROUP BY listing_id""")}
    return render(request, c, "listing_shipper_home.html", listings=mine, views=views, statuses=listing.LISTING_STATUSES)


@app.get("/shipper/listings/new", response_class=HTMLResponse)
def shipper_listing_new(request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    return render(request, c, "listing_new.html", form=_listing_form_ctx(u), rate_bases=listing.RATE_BASES)


@app.post("/shipper/listings/new")
async def shipper_listing_create(request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    form = dict((await request.form()).items())
    try:
        fields = listing.parse_listing_form(form)
    except ValueError as e:
        return render(request, c, "listing_new.html", status_code=400, form=form, error=str(e), rate_bases=listing.RATE_BASES)
    lid = listing.create_listing(c, u, fields)
    ref = row(c, "SELECT ref FROM listings WHERE id=?", (lid,))["ref"]
    flash(request, f"Load {ref} is live. Registered carriers can now see it and will contact you directly.")
    return RedirectResponse("/shipper/listings", status_code=303)


@app.post("/shipper/listings/{listing_id}/status")
def shipper_listing_status(listing_id: int, request: Request, status: str = Form(...), u=Depends(need("shipper")), c=Depends(get_db)):
    try:
        listing.set_listing_status(c, u, listing_id, status)
        flash(request, "Listing updated.")
    except LookupError:
        raise HTTPException(404, "Listing not found")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/shipper/listings", status_code=303)


def need_board_viewer(request: Request, c=Depends(get_db)):
    """Registered (active) carriers and Eagle staff can see shipper contact info. Shippers and the public can't."""
    u = user_of(request, c)
    if not u:
        raise NeedLogin()
    if u["role"] == "staff":
        return u, None
    if u["role"] != "carrier":
        raise HTTPException(403, "The load board is for registered carriers. Shippers manage their loads under My loads.")
    p = listing.carrier_profile(c, u["id"])
    if not p or p["status"] != "ACTIVE":
        raise HTTPException(403, "This carrier account is not active. Contact Eagle support.")
    return u, p


@app.get("/board", response_class=HTMLResponse)
def board(request: Request, equipment: str = "", origin: str = "", destination: str = "", ud=Depends(need_board_viewer), c=Depends(get_db)):
    u, prof = ud
    items = listing.open_listings(c, equipment, origin, destination)
    return render(request, c, "listing_board.html", items=items, prof=prof, rate_bases=listing.RATE_BASES,
                  f={"equipment": equipment, "origin": origin, "destination": destination})


@app.get("/board/{listing_id}", response_class=HTMLResponse)
def board_item(listing_id: int, request: Request, ud=Depends(need_board_viewer), c=Depends(get_db)):
    u, prof = ud
    L = row(c, "SELECT * FROM listings WHERE id=?", (listing_id,))
    if not L or (L["status"] != "OPEN" and u["role"] != "staff"):
        raise HTTPException(404, "Listing not found or no longer open")
    if prof:
        listing.log_contact_view(c, listing_id, u["id"])
    return render(request, c, "listing_detail.html", L=L, prof=prof, rate_bases=listing.RATE_BASES)


@app.get("/carrier/signup", response_class=HTMLResponse)
def carrier_signup_page(request: Request, c=Depends(get_db)):
    return render(request, c, "listing_signup_carrier.html", form={}, picked=[])


@app.post("/carrier/signup")
async def carrier_signup(request: Request, c=Depends(get_db)):
    f = await request.form()
    eq = f.getlist("equipment")
    try:
        uid = listing.signup_carrier(c, f.get("company", ""), f.get("contact_name", ""), f.get("email", ""), f.get("phone", ""),
                                     f.get("password", ""), f.get("usdot", ""), f.get("mc", ""), eq, f.get("home_base", ""))
    except ValueError as e:
        form = {k: f.get(k, "") for k in ("company", "contact_name", "email", "phone", "usdot", "mc", "home_base")}
        return render(request, c, "listing_signup_carrier.html", status_code=400, error=str(e), form=form, picked=eq)
    request.session["uid"] = uid
    flash(request, "Welcome! You can now see open loads and contact shippers directly.")
    return RedirectResponse("/board", status_code=303)


@app.get("/staff/listings", response_class=HTMLResponse)
def staff_listings(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    ls = rows(c, "SELECT * FROM listings ORDER BY id DESC LIMIT 300")
    carriers = rows(c, "SELECT * FROM carrier_profiles ORDER BY id DESC LIMIT 300")
    stats = {"open": row(c, "SELECT COUNT(*) n FROM listings WHERE status='OPEN'")["n"],
             "total": row(c, "SELECT COUNT(*) n FROM listings")["n"],
             "shippers": row(c, "SELECT COUNT(*) n FROM users WHERE role='shipper'")["n"],
             "carriers": len(carriers),
             "views": row(c, "SELECT COUNT(*) n FROM listing_contact_views")["n"]}
    return render(request, c, "listing_staff.html", listings=ls, carriers=carriers, stats=stats, statuses=listing.LISTING_STATUSES)


@app.post("/staff/listings/{listing_id}/status")
def staff_listing_status(listing_id: int, request: Request, status: str = Form(...), u=Depends(need("staff")), c=Depends(get_db)):
    try:
        listing.set_listing_status(c, u, listing_id, status)
        flash(request, "Listing updated.")
    except (LookupError, ValueError) as e:
        flash(request, str(e), "err")
    return RedirectResponse("/staff/listings", status_code=303)


@app.post("/staff/listings/carriers/{cid}/status")
def staff_carrier_status(cid: int, request: Request, status: str = Form(...), u=Depends(need("staff")), c=Depends(get_db)):
    if status not in ("ACTIVE", "SUSPENDED"):
        raise HTTPException(400)
    with wf.tx(c):
        c.execute("UPDATE carrier_profiles SET status=? WHERE id=?", (status, cid))
        audit.log(c, f"staff:{u['email']}", "listing.carrier_status", "carrier_profile", cid, payload={"status": status})
    flash(request, f"Carrier {status.lower()}.")
    return RedirectResponse("/staff/listings", status_code=303)


# ------------------------------------------------------------------ shipper portal
def _own_load(c, u, load_id):
    L = row(c, "SELECT * FROM loads WHERE id=? AND shipper_id=?", (load_id, u["shipper_id"]))
    if not L:
        raise HTTPException(404, "Load not found")
    return L


@app.get("/shipper", response_class=HTMLResponse)
def shipper_home(request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    loads = rows(c, "SELECT * FROM loads WHERE shipper_id=? ORDER BY id DESC", (u["shipper_id"],))
    shipper = row(c, "SELECT * FROM shippers WHERE id=?", (u["shipper_id"],))
    return render(request, c, "shipper_home.html", loads=loads, shipper=shipper)


@app.get("/shipper/loads/new", response_class=HTMLResponse)
def load_new(request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    return render(request, c, "load_new.html", cities=geo.city_names(), form={}, accessorials=wf.rate_model(c)["accessorials"])


@app.post("/shipper/loads/new")
async def load_create(request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    form = dict((await request.form()).items())
    try:
        fields = wf.parse_load_form(form, c)
    except ValueError as e:
        return render(request, c, "load_new.html", status_code=400, cities=geo.city_names(), form=form, error=str(e),
                      accessorials=wf.rate_model(c)["accessorials"])
    lid = wf.create_load(c, u["shipper_id"], u["id"], f"shipper:{u['email']}", fields)
    flash(request, "Load created and quote generated.")
    return RedirectResponse(f"/shipper/loads/{lid}", status_code=303)


STEPS = ["Quote", "Accepted", "Booked", "Dispatched", "In transit", "Delivered", "Invoiced"]
STEP_OF = {"QUOTE_PENDING_APPROVAL": 0, "QUOTE_OFFERED": 0, "QUOTE_DECLINED": 0, "QUOTE_REJECTED": 0,
           "RATECON_PENDING_APPROVAL": 1, "BOOKED": 2, "DISPATCH_PENDING_APPROVAL": 2, "DISPATCHED": 3,
           "IN_TRANSIT": 4, "DELIVERED": 5, "INVOICED": 6, "PAID": 6, "CANCELLED": 0}


@app.get("/shipper/loads/{load_id}", response_class=HTMLResponse)
def shipper_load(load_id: int, request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    L = _own_load(c, u, load_id)
    return render(request, c, "shipper_load.html", **_load_ctx(c, L))


def _load_ctx(c, L, staff=False):
    quotes = rows(c, "SELECT * FROM quotes WHERE load_id=? ORDER BY id DESC", (L["id"],))
    for q in quotes:
        q["b"] = json.loads(q["breakdown_json"])
    rc = row(c, "SELECT * FROM rate_cons WHERE load_id=? ORDER BY id DESC LIMIT 1", (L["id"],))
    ctx = {"L": L, "quotes": quotes, "quote": quotes[0] if quotes else None, "rc": rc,
           "tender": row(c, "SELECT * FROM tenders WHERE load_id=? ORDER BY id DESC LIMIT 1", (L["id"],)),
           "events": rows(c, "SELECT * FROM load_events WHERE load_id=? ORDER BY id DESC", (L["id"],)),
           "invoice": row(c, "SELECT * FROM invoices WHERE load_id=? ORDER BY id DESC LIMIT 1", (L["id"],)),
           "steps": STEPS, "step": STEP_OF.get(L["status"], 0),
           "carrier": row(c, "SELECT * FROM carriers WHERE id=?", (L["carrier_of_record_id"],)) if L["carrier_of_record_id"] else None,
           "assign": row(c, """SELECT a.*, t.unit_no FROM assignments a JOIN trucks t ON t.id=a.truck_id WHERE a.load_id=?
                               AND a.status IN ('ACTIVE','PENDING_APPROVAL','COMPLETED') ORDER BY a.id DESC LIMIT 1""", (L["id"],)),
           "acc": json.loads(L["accessorials_json"] or "{}"), "acc_spec": wf.rate_model(c)["accessorials"],
           "now_iso": wf.now().isoformat(timespec="minutes"), "staff": staff,
           "docs": wf.load_documents(c, L["id"]), "map_data": wf.load_map(c, L)}
    if staff:
        ctx["shipper"] = row(c, "SELECT * FROM shippers WHERE id=?", (L["shipper_id"],))
        ctx["audit"] = rows(c, """SELECT * FROM audit_log WHERE (subject_type='load' AND subject_id=?) OR
              (subject_type='quote' AND subject_id IN (SELECT id FROM quotes WHERE load_id=?)) OR
              (subject_type='rate_con' AND subject_id IN (SELECT id FROM rate_cons WHERE load_id=?)) OR
              (subject_type='assignment' AND subject_id IN (SELECT id FROM assignments WHERE load_id=?))
              ORDER BY id DESC""", (L["id"],) * 4)
        ctx["oop"] = __import__("app.dispatch", fromlist=["x"]).out_of_profile(L, wf.dispatch_cfg(c))
    return ctx


@app.post("/shipper/quotes/{qid}/accept")
def quote_accept(qid: int, request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    q = row(c, "SELECT * FROM quotes WHERE id=?", (qid,))
    if not q:
        raise HTTPException(404)
    _own_load(c, u, q["load_id"])
    try:
        wf.accept_quote(c, qid, f"shipper:{u['email']}")
        flash(request, "Quote accepted. A tender was created and the rate confirmation is being issued.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/shipper/loads/{q['load_id']}", status_code=303)


@app.post("/shipper/quotes/{qid}/decline")
def quote_decline(qid: int, request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    q = row(c, "SELECT * FROM quotes WHERE id=?", (qid,))
    if not q:
        raise HTTPException(404)
    _own_load(c, u, q["load_id"])
    try:
        wf.decline_quote(c, qid, f"shipper:{u['email']}")
        flash(request, "Quote declined.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/shipper/loads/{q['load_id']}", status_code=303)


@app.post("/shipper/loads/{load_id}/requote")
def shipper_requote(load_id: int, request: Request, u=Depends(need("shipper")), c=Depends(get_db)):
    L = _own_load(c, u, load_id)
    if L["status"] not in ("QUOTE_DECLINED", "QUOTE_REJECTED", "QUOTE_OFFERED"):
        flash(request, "A new quote isn't available at this stage.", "err")
    else:
        wf.request_quote(c, load_id, "system:quote-engine")
        flash(request, "New quote generated.")
    return RedirectResponse(f"/shipper/loads/{load_id}", status_code=303)


def _ratecon_response(c, rc_id, fmt, load_ok):
    rc = row(c, "SELECT * FROM rate_cons WHERE id=?", (rc_id,))
    if not rc or rc["status"] != "ISSUED" or not load_ok(rc):
        raise HTTPException(404, "Rate confirmation not available")
    a = row(c, "SELECT t.unit_no, t.description FROM assignments a JOIN trucks t ON t.id=a.truck_id WHERE a.load_id=? AND a.status IN ('ACTIVE','COMPLETED') ORDER BY a.id DESC LIMIT 1", (rc["load_id"],))
    ctx = wf.ratecon_context(c, rc, f"{a['unit_no']} - {a['description']}" if a else None)
    if fmt == "pdf":
        return Response(ratecon.render_pdf(ctx), media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="{rc["rc_number"]}.pdf"'})
    return HTMLResponse(templates.get_template("ratecon_page.html").render(body=ratecon.render_html(ctx), rc=rc))


@app.get("/shipper/ratecons/{rc_id}.{fmt}")
def shipper_ratecon(rc_id: int, fmt: str, u=Depends(need("shipper")), c=Depends(get_db)):
    return _ratecon_response(c, rc_id, fmt, lambda rc: row(c, "SELECT 1 FROM loads WHERE id=? AND shipper_id=?", (rc["load_id"], u["shipper_id"])))


@app.get("/staff/ratecons/{rc_id}.{fmt}")
def staff_ratecon(rc_id: int, fmt: str, u=Depends(need("staff")), c=Depends(get_db)):
    return _ratecon_response(c, rc_id, fmt, lambda rc: True)


# ------------------------------------------------------------------ staff console
@app.get("/staff", response_class=HTMLResponse)
def staff_home(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    wf.expire_stale(c)
    stats = {
        "pending": row(c, "SELECT COUNT(*) n FROM approval_requests WHERE status='PENDING'")["n"],
        "open": row(c, "SELECT COUNT(*) n FROM loads WHERE status NOT IN ('PAID','CANCELLED','QUOTE_DECLINED','QUOTE_REJECTED')")["n"],
        "booked": row(c, "SELECT COUNT(*) n FROM loads WHERE status='BOOKED'")["n"],
        "moving": row(c, "SELECT COUNT(*) n FROM loads WHERE status IN ('DISPATCHED','IN_TRANSIT')")["n"],
        "revenue": row(c, "SELECT COALESCE(SUM(revenue_cents),0) s FROM loads WHERE status IN ('BOOKED','DISPATCHED','IN_TRANSIT','DELIVERED','INVOICED','PAID')")["s"],
        "auto": row(c, "SELECT COUNT(*) n FROM audit_log WHERE auto_approved=1")["n"],
    }
    pend = rows(c, "SELECT * FROM approval_requests WHERE status='PENDING' ORDER BY id DESC LIMIT 5")
    loads = rows(c, "SELECT l.*, s.legal_name shipper FROM loads l JOIN shippers s ON s.id=l.shipper_id ORDER BY l.id DESC LIMIT 8")
    pol = {p: policy.current_policy(c, p) for p in policy.SCOPES}
    ok, n, bad = audit.verify(c)
    return render(request, c, "staff_home.html", stats=stats, pend=pend, loads=loads, pol=pol, chain=(ok, n, bad),
                  bt=wf.carrier_of_record(c, "LEASED_ON"), eagle=wf.carrier_of_record(c, "OWN_AUTHORITY"),
                  bt_auth=db.get_setting(c, "bt_written_authority", False))


@app.post("/staff/mode")
def staff_mode(request: Request, mode: str = Form(...), u=Depends(need("staff")), c=Depends(get_db)):
    try:
        wf.switch_mode(c, mode, "staff:jeremy")
        flash(request, f"Operating mode is now {mode}. Applies to NEW tenders; existing rate cons are unchanged.")
    except ValueError as e:
        flash(request, str(e), "err")
    return back(request, "/staff")


@app.post("/staff/settings/bt-authority")
def staff_bt_auth(request: Request, on: str = Form("0"), u=Depends(need("staff")), c=Depends(get_db)):
    db.set_setting(c, "bt_written_authority", on == "1")
    audit.log(c, "staff:jeremy", "settings.bt_written_authority", "settings", None, payload={"value": on == "1"})
    flash(request, "Saved.")
    return back(request, "/staff")


@app.get("/staff/loads", response_class=HTMLResponse)
def staff_loads(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    loads = rows(c, "SELECT l.*, s.legal_name shipper FROM loads l JOIN shippers s ON s.id=l.shipper_id ORDER BY l.id DESC")
    return render(request, c, "staff_loads.html", loads=loads)


@app.get("/staff/loads/{load_id}", response_class=HTMLResponse)
def staff_load(load_id: int, request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    L = row(c, "SELECT * FROM loads WHERE id=?", (load_id,))
    if not L:
        raise HTTPException(404)
    return render(request, c, "staff_load.html", **_load_ctx(c, L, staff=True))


@app.post("/staff/loads/{load_id}/advance")
def staff_advance(load_id: int, request: Request, to: str = Form(...), u=Depends(need("staff")), c=Depends(get_db)):
    try:
        wf.advance_load(c, load_id, to)
    except ValueError as e:
        flash(request, str(e), "err")
    return back(request, f"/staff/loads/{load_id}")


@app.get("/staff/approvals", response_class=HTMLResponse)
def approvals(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    wf.expire_stale(c)
    pending = rows(c, "SELECT * FROM approval_requests WHERE status='PENDING' ORDER BY id")
    done = rows(c, "SELECT * FROM approval_requests WHERE status!='PENDING' ORDER BY id DESC LIMIT 25")
    for r in pending + done:
        r["load_id"] = _load_for(c, r)
    return render(request, c, "approvals.html", pending=pending, done=done, pol={p: policy.current_policy(c, p) for p in policy.SCOPES})


def _load_for(c, r):
    q = {"QUOTE": "SELECT load_id FROM quotes WHERE id=?", "RATECON": "SELECT load_id FROM rate_cons WHERE id=?",
         "ASSIGNMENT": "SELECT load_id FROM assignments WHERE id=?", "INVOICE": "SELECT load_id FROM invoices WHERE id=?"}.get(r["kind"])
    x = row(c, q, (r["subject_id"],)) if q else None
    return x["load_id"] if x else None


@app.post("/staff/approvals/{rid}/{action}")
def approval_decide(rid: int, action: str, request: Request, reason: str = Form(""), u=Depends(need("staff")), c=Depends(get_db)):
    if action not in ("approve", "reject"):
        raise HTTPException(404)
    try:
        wf.decide_approval(c, rid, action == "approve", "staff:jeremy", reason)
        flash(request, f"Request #{rid} {'approved' if action == 'approve' else 'rejected'}.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/staff/approvals", status_code=303)


@app.post("/staff/policy")
def policy_set(request: Request, scope: str = Form(...), threshold: float = Form(...), u=Depends(need("staff")), c=Depends(get_db)):
    if scope not in policy.SCOPES or threshold <= 0:
        flash(request, "Bad policy values", "err")
    else:
        policy.set_threshold(c, scope, quoting.cents(threshold), "staff:jeremy")
        flash(request, f"{scope} threshold set to ${threshold:,.2f} (logged).")
    return RedirectResponse("/staff/approvals", status_code=303)


@app.get("/staff/dispatch", response_class=HTMLResponse)
def staff_dispatch(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    board, states = wf.dispatch_board(c)
    fleet = []
    for t, st, s in states:
        fleet.append({"t": t, "st": st, "s": s, "jobs": wf.active_assignments(c, t["id"])})
    assigned = rows(c, """SELECT a.*, l.load_number, l.origin_city, l.dest_city, l.status load_status, l.id lid, t.unit_no,
                          l.pickup_start FROM assignments a JOIN loads l ON l.id=a.load_id JOIN trucks t ON t.id=a.truck_id
                          WHERE a.status IN ('ACTIVE','PENDING_APPROVAL') ORDER BY l.pickup_start""")
    threshold = policy.current_policy(c, "ASSIGNMENT")["threshold_cents"]
    pts = [{"lat": f["s"]["lat"], "lng": f["s"]["lng"], "label": f"{f['t']['unit_no']} (ELD)", "kind": "truck"} for f in fleet]
    lines = []
    for b in board:
        L = b["load"]
        pts.append({"lat": L["origin_lat"], "lng": L["origin_lng"], "label": f"{L['load_number']} pickup: {L['origin_city']}", "kind": "origin"})
        pts.append({"lat": L["dest_lat"], "lng": L["dest_lng"], "label": f"{L['load_number']} delivery: {L['dest_city']}", "kind": "dest"})
        lines.append({"a": [L["origin_lat"], L["origin_lng"]], "b": [L["dest_lat"], L["dest_lng"]], "label": L["load_number"]})
    return render(request, c, "dispatch.html", board=board, fleet=fleet, assigned=assigned, threshold=threshold,
                  map_data={"points": pts, "lines": lines})


@app.post("/staff/dispatch/assign")
def dispatch_assign(request: Request, load_id: int = Form(...), truck_id: int = Form(...), u=Depends(need("staff")), c=Depends(get_db)):
    try:
        wf.assign_load(c, load_id, truck_id, "staff:jeremy")
        flash(request, "Dispatch recorded - see status on the load.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/staff/dispatch", status_code=303)


@app.post("/staff/assignments/{aid}/ack")
def assignment_ack(aid: int, request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    try:
        wf.carrier_ack(c, aid)
    except ValueError as e:
        flash(request, str(e), "err")
    return back(request, "/staff/dispatch")


@app.post("/staff/eld/poll")
def eld_poll(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    r = eld.poll_once(c)
    flash(request, f"Mock Rock ELD polled: {r['locations']} locations, {r['hos']} HOS clocks.")
    return back(request, "/staff/fleet")


@app.get("/staff/fleet", response_class=HTMLResponse)
def staff_fleet(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    fleet = []
    for t in rows(c, "SELECT * FROM trucks ORDER BY id"):
        fleet.append({"t": t, "eq": json.loads(t["equipment_json"]), "s": eld.latest_state(c, t["id"]),
                      "drv": row(c, "SELECT * FROM drivers WHERE truck_id=?", (t["id"],)),
                      "pings": rows(c, "SELECT * FROM tracking_pings WHERE truck_id=? ORDER BY id DESC LIMIT 5", (t["id"],)),
                      "dvirs": rows(c, "SELECT * FROM dvir_reports WHERE truck_id=? ORDER BY id DESC LIMIT 3", (t["id"],))})
    return render(request, c, "fleet.html", fleet=fleet, cities=geo.city_names(), poll_s=config.ELD_POLL_SECONDS)


@app.post("/staff/eld/mock/{truck_id}")
def eld_mock(truck_id: int, request: Request, city: str = Form(""), drive: str = Form(""), shift: str = Form(""),
             cycle: str = Form(""), duty: str = Form(""), u=Depends(need("staff")), c=Depends(get_db)):
    try:
        eld.set_mock_state(c, truck_id, city.strip() or None, drive, shift, cycle, duty or None)
        eld.poll_once(c)
        audit.log(c, "staff:jeremy", "eld.mock_state_set", "truck", truck_id, payload={"city": city, "drive": drive, "shift": shift, "cycle": cycle})
        flash(request, "Mock ELD state updated and re-polled.")
    except (ValueError, geo.GeocodeError, KeyError) as e:
        flash(request, str(e), "err")
    return RedirectResponse("/staff/fleet", status_code=303)


@app.get("/staff/rates", response_class=HTMLResponse)
def rates(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    m = wf.rate_model(c)
    return render(request, c, "rates.html", m=m, fsc=quoting.fuel_surcharge_per_mile(m), dm=db.get_setting(c, "dispatch_model", config.DEFAULT_DISPATCH_MODEL))


@app.post("/staff/rates")
async def rates_save(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    f = await request.form()
    m = wf.rate_model(c)
    try:
        for k in ("rate_per_mile", "min_rate_per_mile", "road_factor", "deadhead_rate_per_mile", "deadhead_free_miles", "diesel_price",
                  "fsc_baseline_price", "fsc_mpg", "minimum_charge", "cost_per_mile"):
            if f.get(k) not in (None, ""):
                m[k] = float(f[k])
        for code, spec in m["accessorials"].items():
            if f.get("acc_" + code) not in (None, ""):
                spec[1] = float(f["acc_" + code])
        for eq in list(m["equipment_adders_per_mile"]):
            if f.get("adder_" + eq) not in (None, ""):
                m["equipment_adders_per_mile"][eq] = float(f["adder_" + eq])
        if m["road_factor"] < 1.0 or m["rate_per_mile"] < 0:
            raise ValueError("road factor must be >= 1.0")
        m = quoting.merged_model(m)
        db.set_setting(c, "rate_model", m)
        audit.log(c, "staff:jeremy", "rate_model.updated", "settings", None, payload={"rate_per_mile": m["rate_per_mile"], "min_rate_per_mile": m["min_rate_per_mile"]})
        flash(request, "Rate model saved. (The $2.00/mi floor can't be set lower.)")
    except ValueError as e:
        flash(request, f"Not saved: {e}", "err")
    return RedirectResponse("/staff/rates", status_code=303)


@app.get("/staff/payments", response_class=HTMLResponse)
def payments(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    return render(request, c, "payments.html",
                  payments=rows(c, "SELECT * FROM payments ORDER BY id DESC"),
                  invoices=rows(c, "SELECT i.*, l.load_number FROM invoices i JOIN loads l ON l.id=i.load_id ORDER BY i.id DESC"))


@app.post("/staff/payments")
def payment_create(request: Request, direction: str = Form(...), counterparty: str = Form(""), amount: str = Form(""),
                   method: str = Form("ACH"), memo: str = Form(""), invoice_id: str = Form(""), u=Depends(need("staff")), c=Depends(get_db)):
    try:
        pid = wf.record_payment(c, direction, counterparty, float(amount or 0), method, memo, int(invoice_id) if invoice_id else None)
        p = row(c, "SELECT status FROM payments WHERE id=?", (pid,))
        flash(request, "Payment recorded." if p["status"] == "COMPLETED" else "Payment is held for your approval (>= threshold).")
    except (ValueError, TypeError) as e:
        flash(request, str(e), "err")
    return RedirectResponse("/staff/payments", status_code=303)


@app.get("/staff/audit", response_class=HTMLResponse)
def audit_page(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    ok, n, bad = audit.verify(c)
    entries = rows(c, "SELECT * FROM audit_log ORDER BY id DESC LIMIT 200")
    return render(request, c, "audit.html", entries=entries, chain=(ok, n, bad))


# ------------------------------------------------------------------ documents (BOL / POD)
async def _read_upload(file: UploadFile):
    data = await file.read(documents.MAX_BYTES + 1)
    return file.filename or "upload", data


def _doc_access(c, u, doc):
    if u["role"] == "staff":
        return True
    if u["role"] == "shipper":
        return bool(row(c, "SELECT 1 FROM loads WHERE id=? AND shipper_id=?", (doc["load_id"], u["shipper_id"])))
    if u["role"] == "driver":
        return any(l["id"] == doc["load_id"] for l in _driver_all_loads(c, u["driver_id"]))
    return False


def _driver_all_loads(c, driver_id):
    d = row(c, "SELECT truck_id FROM drivers WHERE id=?", (driver_id,))
    return rows(c, "SELECT l.id FROM assignments a JOIN loads l ON l.id=a.load_id WHERE a.truck_id=?", (d["truck_id"],)) if d else []


def _file_user(request: Request, c=Depends(get_db)):
    u = user_of(request, c)
    if not u:
        raise NeedLogin()
    return u


@app.get("/files/{doc_id}")
def get_file(doc_id: int, u=Depends(_file_user), c=Depends(get_db)):
    doc = row(c, "SELECT * FROM documents WHERE id=?", (doc_id,))
    if not doc or not _doc_access(c, u, doc):
        raise HTTPException(404)
    p = documents.path_of(doc["stored_name"])
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type=doc["mime"], filename=doc["filename"], content_disposition_type="inline")


@app.get("/files/{doc_id}/thumb")
def get_thumb(doc_id: int, u=Depends(_file_user), c=Depends(get_db)):
    doc = row(c, "SELECT * FROM documents WHERE id=?", (doc_id,))
    if not doc or not _doc_access(c, u, doc) or not doc["thumb_name"]:
        raise HTTPException(404)
    p = documents.thumb_path_of(doc["thumb_name"])
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg")


@app.post("/staff/loads/{load_id}/documents")
async def staff_upload(load_id: int, request: Request, doc_type: str = Form(...), file: UploadFile = File(...),
                       u=Depends(need("staff")), c=Depends(get_db)):
    name, data = await _read_upload(file)
    try:
        wf.upload_document(c, load_id, doc_type, name, data, "staff:jeremy")
        flash(request, f"{doc_type.upper()} uploaded.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/staff/loads/{load_id}", status_code=303)


# ------------------------------------------------------------------ notifications outbox
@app.get("/staff/outbox", response_class=HTMLResponse)
def outbox(request: Request, channel: str = "", event: str = "", u=Depends(need("staff")), c=Depends(get_db)):
    wf.expire_stale(c)
    q, args = "SELECT * FROM outbox WHERE 1=1", []
    if channel in ("SMS", "EMAIL"):
        q += " AND channel=?"; args.append(channel)
    if event in notifications.EVENT_LABELS:
        q += " AND event=?"; args.append(event)
    msgs = rows(c, q + " ORDER BY id DESC LIMIT 200", args)
    total = row(c, "SELECT COUNT(*) n FROM outbox")["n"]
    return render(request, c, "outbox.html", msgs=msgs, total=total, channel=channel, event=event,
                  providers=notifications.provider_status(), events=notifications.EVENT_LABELS)


@app.post("/staff/outbox/test")
def outbox_test(request: Request, u=Depends(need("staff")), c=Depends(get_db)):
    n = notifications.notify(c, "test")
    flash(request, f"Queued {n} test message(s) in the local outbox. Nothing was sent.")
    return RedirectResponse("/staff/outbox", status_code=303)


# ------------------------------------------------------------------ driver mobile view
def _driver_ctx_user(request: Request, driver_id: int | None = None, c=Depends(get_db)):
    u = user_of(request, c)
    if not u or u["role"] not in ("driver", "staff"):
        raise NeedLogin()
    if u["role"] == "driver":
        did = u["driver_id"]
    else:                                  # Jeremy can preview the driver screen
        did = driver_id or request.session.get("preview_driver") or (row(c, "SELECT id FROM drivers WHERE is_demo=0 ORDER BY id LIMIT 1") or {"id": None})["id"]
        request.session["preview_driver"] = did
    d = row(c, "SELECT * FROM drivers WHERE id=?", (did,)) if did else None
    if not d:
        raise HTTPException(404, "No driver profile")
    return u, d


def need_driver(request: Request, driver_id: int | None = None, c=Depends(get_db)):
    return _driver_ctx_user(request, driver_id, c)


def _dvir_today(c, truck_id):
    midnight = wf.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    return row(c, "SELECT * FROM dvir_reports WHERE truck_id=? AND ts>=? ORDER BY id DESC LIMIT 1", (truck_id, midnight))


@app.get("/driver", response_class=HTMLResponse)
def driver_home(request: Request, ud=Depends(need_driver), c=Depends(get_db)):
    u, d = ud
    loads = wf.driver_loads(c, d["id"])
    cur = loads[0] if loads else None
    truck = row(c, "SELECT * FROM trucks WHERE id=?", (d["truck_id"],))
    ctx = {"d": d, "truck": truck, "cur": cur, "upcoming": loads[1:], "hos": eld.latest_state(c, d["truck_id"]),
           "dvir": _dvir_today(c, d["truck_id"]), "is_today": False, "docs": [], "map_data": None,
           "staff_preview": u["role"] == "staff", "acc_pending": row(c, "SELECT COUNT(*) n FROM assignments WHERE truck_id=? AND status='PENDING_APPROVAL'", (d["truck_id"],))["n"]}
    if cur:
        ctx["is_today"] = cur["pickup_start"][:10] == wf.now().date().isoformat()
        ctx["docs"] = wf.load_documents(c, cur["id"])
        ctx["map_data"] = wf.load_map(c, cur)
        ctx["step"] = wf.DRIVER_FLOW.index(cur["driver_status"]) if cur["driver_status"] else -1
        ctx["has_bol"] = any(x["doc_type"] == "BOL" for x in ctx["docs"])
        ctx["has_pod"] = any(x["doc_type"] == "POD" for x in ctx["docs"])
    return render(request, c, "driver.html", **ctx)


def _driver_owns(c, d, load_id):
    return any(l["id"] == load_id for l in wf.driver_loads(c, d["id"]))


@app.post("/driver/status")
def driver_status(request: Request, load_id: int = Form(...), status: str = Form(...), ud=Depends(need_driver), c=Depends(get_db)):
    u, d = ud
    if not _driver_owns(c, d, load_id):
        raise HTTPException(404)
    try:
        wf.set_driver_status(c, load_id, status, f"driver:{u['email']}")
        flash(request, "Status updated: " + wf.DRIVER_LABELS[status])
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/driver", status_code=303)


@app.post("/driver/loads/{load_id}/documents")
async def driver_upload(load_id: int, request: Request, doc_type: str = Form(...), file: UploadFile = File(...),
                        ud=Depends(need_driver), c=Depends(get_db)):
    u, d = ud
    if not _driver_owns(c, d, load_id):
        raise HTTPException(404)
    name, data = await _read_upload(file)
    try:
        wf.upload_document(c, load_id, doc_type, name, data, f"driver:{u['email']}", d["id"])
        flash(request, f"{doc_type.upper()} uploaded." + (" Delivery complete!" if doc_type.upper() == "POD" else " You're marked loaded."))
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/driver", status_code=303)


@app.post("/driver/dvir")
async def driver_dvir(request: Request, ud=Depends(need_driver), c=Depends(get_db)):
    u, d = ud
    f = await request.form()
    loads = wf.driver_loads(c, d["id"])
    try:
        wf.submit_dvir(c, d["truck_id"], d["id"], loads[0]["id"] if loads else None,
                       {k: f.get("item_" + k) for k, _ in wf.DVIR_ITEMS}, f.get("notes", ""), f"driver:{u['email']}")
        flash(request, "Pre-trip DVIR submitted.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/driver", status_code=303)
