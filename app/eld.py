"""Mock Rock ELD adapter + poller.

The real Rock ELD Open API (X-Api-Key; polled, no webhooks) would be implemented behind the same
`EldAdapter` interface (locations, driver HOS clocks). This prototype ships ONLY the mock: fake,
slightly drifting positions and HOS values stored in the `eld_mock` table so the demo can set them.
"""
import random
import threading
import time
from abc import ABC, abstractmethod

from . import config, db
from .db import now_iso
from .geo import geocode


class EldAdapter(ABC):
    name = "abstract"

    @abstractmethod
    def get_locations(self) -> list[dict]:
        """[{vehicle_id, lat, lng, speed, odometer, engine_state, ts}]"""

    @abstractmethod
    def get_driver_hos(self) -> list[dict]:
        """[{driver_id, duty_status, drive_rem_h, shift_rem_h, cycle_rem_h, violation}]"""


class MockRockEldAdapter(EldAdapter):
    name = "mock-rock-eld"

    def __init__(self, conn):
        self.c = conn

    def get_locations(self):
        out = []
        for r in db.rows(self.c, "SELECT t.eld_vehicle_id, m.* FROM eld_mock m JOIN trucks t ON t.id=m.truck_id"):
            jitter = lambda: random.uniform(-0.01, 0.01)          # ~0.7 mi of drift (parked/yard)
            out.append({"vehicle_id": r["eld_vehicle_id"], "truck_id": r["truck_id"], "lat": r["lat"] + jitter(),
                        "lng": r["lng"] + jitter(), "speed": 0.0, "odometer": 188_000.0 + r["truck_id"] * 1000,
                        "engine_state": "OFF" if r["duty_status"] == "OFF_DUTY" else "ON", "ts": now_iso()})
        return out

    def get_driver_hos(self):
        out = []
        for r in db.rows(self.c, "SELECT d.eld_driver_id, d.id AS driver_id, m.* FROM drivers d JOIN eld_mock m ON m.truck_id=d.truck_id"):
            out.append({"driver_id": r["driver_id"], "duty_status": r["duty_status"], "drive_rem_h": r["drive_rem_h"],
                        "shift_rem_h": r["shift_rem_h"], "cycle_rem_h": r["cycle_rem_h"],
                        "violation": int(r["drive_rem_h"] < 0 or r["shift_rem_h"] < 0 or r["cycle_rem_h"] < 0)})
        return out


def poll_once(conn, adapter: EldAdapter | None = None) -> dict:
    adapter = adapter or MockRockEldAdapter(conn)
    ts = now_iso()
    n_loc = n_hos = 0
    for loc in adapter.get_locations():
        conn.execute("INSERT INTO tracking_pings(truck_id,ts,lat,lng,speed,odometer,engine_state,source) VALUES(?,?,?,?,?,?,?,?)",
                     (loc["truck_id"], ts, loc["lat"], loc["lng"], loc["speed"], loc["odometer"], loc["engine_state"], adapter.name))
        n_loc += 1
    for h in adapter.get_driver_hos():
        conn.execute("INSERT INTO hos_status(driver_id,ts,duty_status,drive_rem_h,shift_rem_h,cycle_rem_h,violation) VALUES(?,?,?,?,?,?,?)",
                     (h["driver_id"], ts, h["duty_status"], h["drive_rem_h"], h["shift_rem_h"], h["cycle_rem_h"], h["violation"]))
        n_hos += 1
    # keep the tables small for a prototype
    conn.execute("DELETE FROM tracking_pings WHERE id NOT IN (SELECT id FROM tracking_pings ORDER BY id DESC LIMIT 500)")
    conn.execute("DELETE FROM hos_status WHERE id NOT IN (SELECT id FROM hos_status ORDER BY id DESC LIMIT 500)")
    return {"ts": ts, "locations": n_loc, "hos": n_hos, "source": adapter.name}


def set_mock_state(conn, truck_id, city=None, drive_rem_h=None, shift_rem_h=None, cycle_rem_h=None, duty_status=None):
    cur = db.row(conn, "SELECT * FROM eld_mock WHERE truck_id=?", (truck_id,))
    if not cur:
        raise KeyError(truck_id)
    if city:
        label, la, lo = geocode(city)
        cur.update(city=label, lat=la, lng=lo)
    for k, v in (("drive_rem_h", drive_rem_h), ("shift_rem_h", shift_rem_h), ("cycle_rem_h", cycle_rem_h), ("duty_status", duty_status)):
        if v not in (None, ""):
            cur[k] = float(v) if k.endswith("_h") else v
    conn.execute("UPDATE eld_mock SET lat=?,lng=?,city=?,drive_rem_h=?,shift_rem_h=?,cycle_rem_h=?,duty_status=?,updated_at=? WHERE truck_id=?",
                 (cur["lat"], cur["lng"], cur["city"], cur["drive_rem_h"], cur["shift_rem_h"], cur["cycle_rem_h"],
                  cur["duty_status"], now_iso(), truck_id))


def latest_state(conn, truck_id) -> dict | None:
    """Latest polled ping + HOS for a truck (falls back to the mock state row)."""
    m = db.row(conn, "SELECT * FROM eld_mock WHERE truck_id=?", (truck_id,))
    ping = db.row(conn, "SELECT * FROM tracking_pings WHERE truck_id=? ORDER BY id DESC LIMIT 1", (truck_id,))
    drv = db.row(conn, "SELECT id FROM drivers WHERE truck_id=?", (truck_id,))
    hos = db.row(conn, "SELECT * FROM hos_status WHERE driver_id=? ORDER BY id DESC LIMIT 1", (drv["id"],)) if drv else None
    if not m:
        return None
    return {"lat": ping["lat"] if ping else m["lat"], "lng": ping["lng"] if ping else m["lng"],
            "polled_at": ping["ts"] if ping else None, "city": m["city"],
            "drive_rem_h": hos["drive_rem_h"] if hos else m["drive_rem_h"],
            "shift_rem_h": hos["shift_rem_h"] if hos else m["shift_rem_h"],
            "cycle_rem_h": hos["cycle_rem_h"] if hos else m["cycle_rem_h"],
            "duty_status": hos["duty_status"] if hos else m["duty_status"]}


class Poller(threading.Thread):
    daemon = True

    def __init__(self, interval=config.ELD_POLL_SECONDS):
        super().__init__(name="eld-poller")
        self.interval = interval
        self._halt = threading.Event()

    def run(self):
        conn = db.connect()
        while not self._halt.is_set():
            try:
                poll_once(conn)
                from . import notifications
                notifications.check_expiring(conn)      # approval-expiring warnings even if nobody opens a page
            except Exception as e:                    # never kill the app because of the poller
                print("ELD poll failed:", e)
            self._halt.wait(self.interval)

    def stop(self):
        self._halt.set()
