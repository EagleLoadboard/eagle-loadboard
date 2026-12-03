"""Runtime configuration + default rate model / dispatch settings.

Everything here is a PLACEHOLDER for the prototype, not Eagle's real rates.
Values are copied into the `settings` table on first run and editable in the UI.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- deployment / environment
# APP_ENV=production turns on the production guards (a real SESSION_SECRET is required, demo seed data is off by default).
APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
IS_PRODUCTION = APP_ENV == "production"

# BOARD_MODE
#   listing_only (DEFAULT, public launch): Eagle is a direct load-LISTING board only, not a freight broker.
#                Shippers post loads with their own contact info; registered carriers browse and contact shippers
#                directly. No quotes, rate cons, tenders, dispatch, invoices or freight payments run in this mode.
#   full_ops   : everything built so far (instant quotes, rate cons, dispatch, driver app, invoicing, payments).
#                Only for use under Big Transport's lease or once Eagle's own authority is active.
BOARD_MODES = ("listing_only", "full_ops")
BOARD_MODE = os.environ.get("BOARD_MODE", "listing_only").strip().lower()
if BOARD_MODE not in BOARD_MODES:
    raise RuntimeError(f"BOARD_MODE must be one of {BOARD_MODES}, got {BOARD_MODE!r}")


def board_mode() -> str:
    """Read at request time (not import time) so tests can flip it with monkeypatch."""
    return BOARD_MODE


def is_listing_only() -> bool:
    return BOARD_MODE == "listing_only"


def _db_path_from_env() -> str:
    """EAGLE_DB (legacy) > DATABASE_URL (sqlite:////abs/path.db or sqlite:///rel.db) > ./data/eagle.db."""
    if os.environ.get("EAGLE_DB"):
        return os.environ["EAGLE_DB"]
    url = os.environ.get("DATABASE_URL", "").strip()
    if url:
        if not url.startswith("sqlite:///"):
            raise RuntimeError("DATABASE_URL: only sqlite:/// URLs are supported today (use a persistent disk). "
                               "Postgres support is a later step.")
        p = url[len("sqlite:///"):]
        return p if p.startswith("/") else str(BASE_DIR / p)
    return str(BASE_DIR / "data" / "eagle.db")


DB_PATH = _db_path_from_env()
TZ_NAME = "America/Boise"          # prototype: all times shown/entered in Jeremy's zone
_DEV_SECRET = "dev-only-demo-secret-change-me"
SECRET_KEY = os.environ.get("SESSION_SECRET") or os.environ.get("EAGLE_SECRET") or _DEV_SECRET
if IS_PRODUCTION and (SECRET_KEY == _DEV_SECRET or len(SECRET_KEY) < 32):
    raise RuntimeError("APP_ENV=production needs SESSION_SECRET set to a random value of 32+ characters")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", os.environ.get("EAGLE_BASE_URL", "http://127.0.0.1:8750")).rstrip("/")
SECURE_COOKIES = PUBLIC_BASE_URL.startswith("https://")
# Demo accounts/loads (password demo1234) are seeded only in development unless SEED_DEMO says otherwise.
SEED_DEMO = os.environ.get("SEED_DEMO", "0" if IS_PRODUCTION else "1") == "1"
# Optional first staff (admin) login for a production DB with no demo seed. Created once at startup if missing.
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_NAME = os.environ.get("ADMIN_NAME", "Jeremy")
ELD_POLL_SECONDS = int(os.environ.get("EAGLE_ELD_POLL_SECONDS", "60"))
DISABLE_POLLER = os.environ.get("EAGLE_DISABLE_POLLER") == "1"

LISTING_NOTICE = ("Eagle is a direct load-listing board only, not a freight broker. "
                  "Shippers and carriers contract and settle directly.")

APPROVAL_THRESHOLD_CENTS = 100_000      # >= $1,000.00 needs Jeremy
APPROVAL_EXPIRY_HOURS = 48

DEFAULT_RATE_MODEL = {
    "rate_per_mile": 2.60,            # $/loaded mile (placeholder)
    "min_rate_per_mile": 2.00,        # hard floor: line haul is never below this
    "equipment_adders_per_mile": {"hotshot_flatbed": 0.0, "gooseneck_40": 0.15, "partial_flatbed": 0.0, "step_deck": 0.10},
    "road_factor": 1.20,              # haversine * road_factor ~ road miles
    "deadhead_rate_per_mile": 1.00,
    "deadhead_free_miles": 25,
    "diesel_price": 4.20,             # $/gal, manual input (no fuel API)
    "fsc_baseline_price": 3.50,
    "fsc_mpg": 11.0,
    "minimum_charge": 350.00,
    "accessorials": {                 # code: [label, amount, per_unit?]
        "tarp": ["Tarping", 100.0, False],
        "extra_stop": ["Extra stop", 125.0, True],
        "special_securement": ["Chains / special securement", 75.0, False],
        "after_hours": ["After-hours / weekend pickup", 150.0, False],
        "oversize_handling": ["Oversize handling fee (permits pass-through extra)", 250.0, False],
    },
    "cost_per_mile": 1.60,            # internal estimated cost, all miles (placeholder)
    "quote_valid_hours": 48,
}

DEFAULT_DISPATCH_MODEL = {
    "weights": {"hos": 0.25, "deadhead": 0.30, "timing": 0.25, "equipment": 0.20},
    "avg_speed_mph": 50.0,
    "stop_onduty_hours": 1.0,
    "max_deadhead_miles": 300.0,
    "cycle_total_hours": 70.0,
    "max_cargo_width_ft": 8.5,
    "max_cargo_height_ft": 10.0,
}

# ---------------------------------------------------------------- niche (locked by Jeremy, Nov 18 2026)
# The board takes hotshot and partial flatbed loads ONLY. Everything else is declined with a friendly message.
EQUIPMENT_TYPES = {                       # the only equipment a shipper can pick when creating a load
    "hotshot_flatbed": "Hotshot flatbed (bumper-pull or gooseneck)",
    "gooseneck_40": "Hotshot gooseneck flatbed (up to 40 ft)",
    "partial_flatbed": "Partial flatbed (shares or needs part of a deck)",
    "step_deck": "Step deck (hotshot weight only)",
}
OTHER_EQUIPMENT = "other"
OTHER_EQUIPMENT_LABEL = "Something else (van, reefer, tanker, full truckload...)"
# Display-only labels for rows created before the niche lock; never offered on the form.
LEGACY_EQUIPMENT_LABELS = {"dry_van_53": "53 ft dry van (legacy, not offered)"}
ALL_EQUIPMENT_LABELS = {**LEGACY_EQUIPMENT_LABELS, **EQUIPMENT_TYPES}

# PLACEHOLDER hotshot weight ceiling (lb). Only applied to step deck, which is accepted ONLY under this limit.
# Jeremy sets the real number once the truck's GVWR/GCWR and trailer rating are confirmed.
HOTSHOT_MAX_LBS = 16_500

NICHE_HEADLINE = "Hotshot and partial flatbed freight only"
NICHE_MESSAGE = (
    "Thanks for looking at Eagle. We only move hotshot and partial flatbed freight, so we can't quote vans, reefers, "
    "tankers or full truckloads. A general load board or your usual broker will serve that load better. "
    "If it is really flatbed freight, pick the closest flatbed option above or describe it in the notes."
)
STEP_DECK_MESSAGE = (
    "Step deck loads on Eagle are for hotshot-weight freight only (up to {limit:,} lb). "
    "Heavier step deck freight is outside our niche for now, so we can't quote it."
)
