# Eagle Load Board

> **BOARD_MODE** (Dec 2, 2026). The default is now `listing_only`, the public non-broker launch mode. In this mode, shippers post hotshot and partial flatbed loads with their own contact info. Registered carriers browse those loads and contact shippers directly. Quote, rate con, dispatch, driver, invoice and payment routes return 404.
>
> - **Full app:** set `BOARD_MODE=full_ops` to bring back the full prototype unchanged. The test suite runs the legacy tests in `full_ops` and `tests/test_listing.py` in `listing_only`.
> - **Production:** see `Dockerfile`, `render.yaml`, `.env.example` and `LAUNCH.md`. The env vars are `APP_ENV`, `BOARD_MODE`, `SESSION_SECRET`, `DATABASE_URL` (sqlite:///), `PUBLIC_BASE_URL`, `SEED_DEMO`, `ADMIN_EMAIL`/`ADMIN_PASSWORD`, and `EAGLE_EMAIL_PROVIDER` (outbox|resend|smtp) with `RESEND_API_KEY`/`EMAIL_FROM`/`SMTP_*`. The health check is `GET /healthz`.
> - **Run locally in listing mode:** `./start.sh`. For the old app, run `BOARD_MODE=full_ops ./start.sh`.


Local-only prototype of the Eagle load board described in `/workspace/eagle-technology/eagle-load-board-architecture.md` (v0.2).
FastAPI + SQLite + server-rendered Jinja pages. **No external accounts, no paid APIs, no network calls** (the optional LLM
explanation is only used if a key is already in the environment; none is required). All seed data is clearly fake.

## Run it
```bash
cd /workspace/eagle-loadboard
./start.sh            # foreground, http://127.0.0.1:8750   (creates .venv + installs deps on first run)
./start.sh --bg       # background (log: data/server.log)      ./start.sh --stop   to stop
./start.sh --reset --bg   # wipe + reseed the demo DB
./run_tests.sh        # 121 tests
.venv/bin/python scripts/screenshots.py    # screenshots 01-17   (server must be running)
.venv/bin/python scripts/screenshots2.py   # screenshots 18-24: maps, BOL/POD, outbox, /driver at 390x844
```
Demo logins (password `demo1234`): staff/approver **jeremy@eagle.local**; driver (phone view at **/driver**) **driver1@eagle.local**; fake shippers
`dispatch@acme-fake.example.test`, `logistics@fakeville-oil.example.test`, `orders@notreal-ranch.example.test`.
Or use **/signup** to create a new shipper. (Demo auth only: PBKDF2 passwords + signed session cookie; no CSRF tokens, no IdP.)

## Niche lock (Nov 18, 2026)
Hotshot and **partial flatbed loads only**. Shippers can pick: hotshot flatbed, hotshot gooseneck flatbed (up to 40 ft), partial flatbed, and
step deck **only up to the hotshot weight limit** (`HOTSHOT_MAX_LBS` = 16,500 lb in `app/config.py`, a PLACEHOLDER). Anything else (vans, reefers, tankers,
full truckloads, or the "Something else" option) is declined server-side with a friendly message and no load is created. The landing page and sign-up page
show the niche and the seven positioning points (each tagged In prototype / Planned). Carrier vetting, carrier pay and broker authority are NOT built.
truck-1 runs hotshot, gooseneck and partial flatbed; it cannot run step deck (not a step deck), so those loads show as hard-gated in dispatch.

## What's in it (maps to the brief)
| Area | Where | Notes |
|---|---|---|
| Shipper portal | `/shipper`, `/shipper/loads/new` | Sign-up, create load (origin/destination, pickup + delivery windows, commodity, weight, L/W/H, equipment, accessorials, hazmat flag, notes), live status stepper, quote accept/decline, rate-con download, invoice. Shippers never see cost/margin. |
| Quoting engine | `app/quoting.py`, `/staff/rates` | Per-mile with a **$2.00/mi floor that can't be configured below $2**, equipment adders, deadhead (with free miles), fuel surcharge from diesel price vs baseline / mpg, accessorials, minimum charge. Distance = haversine x road factor (1.2) from a built-in city gazetteer (or typed `lat,lng`). Instant quote on load creation. |
| Tendering | `app/workflow.py` | Accepted quote -> Tender -> Rate Confirmation. **LEASED_ON**: Big Transport is carrier of record and issuer of rate con + invoice (flagged DRAFT until "BT written authority on file" is ticked). **OWN_AUTHORITY**: Eagle issues (stamped TEST ONLY - authority not granted). Switch on the staff dashboard (always a human action, audit-logged, applies to new tenders only). Rate con as HTML and PDF (reportlab). |
| AI dispatch | `app/dispatch.py`, `/staff/dispatch` | Scores each load x truck on HOS remaining (25%), deadhead (30%), timing fit (25%), equipment fit (20%) with a small HOS simulator (11/14/70, 10-h rests). Hard blocks (never overridden): equipment/weight/length mismatch, 70-h cycle exhausted, missing the pickup or delivery window. truck-1 = 2019 Ram 3500 + 40 ft gooseneck. truck-2 is a **fictional demo unit** so ranking has something to compare. The server re-scores on assign (never trusts the browser). |
| Mock Rock ELD | `app/eld.py`, `/staff/fleet` | `EldAdapter` interface + `MockRockEldAdapter`; background poller every 60 s (`EAGLE_ELD_POLL_SECONDS`) writes pings + HOS clocks; fake location/HOS editable on the Fleet page for demos. Real Rock Open API (X-Api-Key, polling) would be a second adapter. |
| LLM explanation | `app/llm.py` | If `EAGLE_LLM_API_KEY`, `XAI_API_KEY` or `OPENAI_API_KEY` is set, an LLM phrases the explanation (only load number, cities, scores are sent; 8 s timeout). Otherwise / on any error: deterministic rule-based text. `EAGLE_LLM_DISABLE=1` forces rules. No key was present when built, so only the rule path ran live. |
| $1,000 approval rule | `app/policy.py`, `/staff/approvals` | Quote, rate con, assignment (exposure = rate), invoice and payment: `amount >= $1,000.00` -> PENDING approval request, nothing executes; below -> auto-runs and writes an audit entry with `auto_approved=1`. Threshold lives in an `approval_policy` row (editable only from the staff UI). Always-human reasons regardless of dollars: hazmat, cargo wider than 8.5 ft / taller than 10 ft, truck mode != load's booked mode. Requests expire after 48 h and **never auto-approve**. |
| Audit log | `app/audit.py`, `/staff/audit` | Hash-chained (sha256 of previous hash + canonical entry), append-only via DB triggers, verified on the dashboard / audit page / `/api/health`. |

Load lifecycle: quote -> (approval) -> offered -> accepted/tender -> (approval) rate con issued = BOOKED -> assigned (approval or auto; BT ack flag in LEASED_ON) -> picked up -> delivered (POD) -> invoice (approval or auto) -> payment recorded -> PAID.

## Round 2 additions
| Area | Where | Notes |
|---|---|---|
| BOL / POD | `app/documents.py`, load detail pages, `/driver` | Driver or staff uploads a photo or PDF per load (JPEG/PNG/WebP/GIF/PDF, 10 MB max; type checked by file contents, random on-disk names, files in `data/uploads/`). Thumbnails (Pillow; PDFs via `pdftoppm`). A BOL on a dispatched load = picked up; a POD = **Delivered** and creates the invoice, which still follows the $1k approval rule. The staff "mark delivered" shortcut now requires a POD on file. Files are served only to staff, the owning shipper, or the assigned driver. |
| Notifications | `app/notifications.py`, `/staff/outbox` | Events: quote ready, booked, dispatched, picked up, delivered, approval needed, approval expiring (once, within 6 h of expiry), plus DVIR defect. SMS and email providers are pluggable (`register_provider`, `EAGLE_SMS_PROVIDER` / `EAGLE_EMAIL_PROVIDER`) and **default to the local outbox**, which is the only provider shipped - nothing is sent, and there is no Twilio/SendGrid/SMTP code. Messages roll back with their transaction; provider failures never break a workflow. Also appended to `data/outbox.log`. |
| Real maps | `app/geocoder.py`, `app/routing.py`, `app/netio.py`, `static/map.js` | Leaflet (vendored locally) + OpenStreetMap tiles on staff load, shipper load, dispatch board and driver screens. Geocoding: coordinates -> built-in city list -> SQLite cache -> **Nominatim** (keyless, identifying User-Agent, max 1 req/s, results and misses cached) -> bare-city fallback. Road miles: cache -> **OSRM public demo** (keyless, throttled) -> haversine x road factor. Quotes record which source was used. Offline (or `EAGLE_ONLINE=0`): no calls, a 60 s cool-down after any failure, built-in fallbacks, and a notice if tiles can't load. Exact `City, ST` matches never hit the network. Street addresses now work in the load form. |
| Driver view | `/driver` | Phone layout (390 px). Today's/next assigned load, both addresses with OSM / Google / `geo:` links and a map, five status buttons (en route, at pickup, loaded, en route to delivery, delivered), camera upload (`capture=environment`), HOS clocks from the mock ELD, and a 12-item pre-trip DVIR checklist (defects need notes and notify Jeremy). Staff can preview it. |

## Seed data (fresh DB)
Three fake shippers and loads in every state: EL-1001/1002 auto-lane booked loads (< $1k), EL-1003 heavy partial-flatbed load (22,000 lb) no Eagle truck fits,
EL-1004 instant quote waiting for the shipper, EL-1005 quote waiting for Jeremy, EL-1006 rate con waiting for Jeremy,
EL-1007 booked $1.3k load whose dispatch will need approval, EL-1008 cheap oversize load (always human), EL-1009 delivered + paid (with fake BOL/POD thumbnails). truck-1 is assigned EL-1001 so `/driver` and the maps have something to show.

## Tests
`./run_tests.sh` - quoting (haversine, $2 floor, minimum charge, deadhead, FSC, accessorials), dispatch scoring (hard gates, deadhead,
timing, HOS rests, ranking, explanation, LLM fallback), approvals (boundary at exactly $1,000.00, auto-run vs queue for quotes /
rate cons / assignments / payments / invoices, always-human reasons, expiry, audit chain + tamper detection + append-only),
and web flows (auth, signup -> load -> quote -> accept -> rate-con PDF, shipper isolation, staff approvals).
Tests use temporary databases and never touch `data/eagle.db`.

## Known gaps / next steps
- Placeholders, not Eagle facts: all rates, truck-1 capacity (14,000 lb - GVWR/CDL question open), lease settlement 80%, BT/Eagle USDOT/MC (blank), Eagle legal name.
- Rate-con terms are demo boilerplate; needs Big Transport's lease + attorney review. No e-signature, no inbound BT rate-con PDF parsing.
- Not built: aggregation / daily-cap guardrails (pending Jeremy's decision), credit review for new shippers, real SMS/email providers, OCR of BOL/POD, offline/PWA driver mode, HEIC photos, route geometry on the map (straight dashed line only), per-stop time zones (everything in America/Boise), multi-stop loads, outside-carrier tendering (Phase 2), Stripe/QuickBooks, real Rock ELD adapter, driver mobile view.
- Prototype security: demo auth, no CSRF tokens, local-only bind (127.0.0.1). Don't expose it.
- Dispatch chaining after a committed load assumes a fresh 10-h reset; one driver per truck.
