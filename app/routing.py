"""Road miles: cache -> OSRM public demo (keyless, throttled) -> haversine x road factor fallback."""
from . import geo, netio
from .db import now_iso

OSRM = "https://router.project-osrm.org/route/v1/driving"


def _key(a, b):
    return f"{a[0]:.4f},{a[1]:.4f}|{b[0]:.4f},{b[1]:.4f}"


def road_miles(a, b, road_factor=1.2, conn=None, use_osrm=True):
    """a, b are (lat, lng). Returns (miles, source) with source in cache|osrm|haversine."""
    fallback = geo.road_miles(*a, *b, road_factor)
    if fallback < 1.0 or not use_osrm:
        return fallback, "haversine"
    key = _key(a, b)
    if conn is not None:
        r = conn.execute("SELECT miles, source FROM route_cache WHERE key=?", (key,)).fetchone()
        if r:
            return r["miles"], "cache"
    try:
        d = netio.get_json(f"{OSRM}/{a[1]:.5f},{a[0]:.5f};{b[1]:.5f},{b[0]:.5f}?overview=false", "osrm")
        if not isinstance(d, dict) or d.get("code") != "Ok":
            raise netio.Offline("osrm: " + str(d.get("code")))
        miles = round(d["routes"][0]["distance"] / 1609.344, 1)
    except (netio.Offline, KeyError, IndexError, TypeError, AttributeError, ValueError):
        return fallback, "haversine"
    if conn is not None:
        conn.execute("INSERT OR REPLACE INTO route_cache(key,miles,source,ts) VALUES(?,?,?,?)", (key, miles, "osrm", now_iso()))
    return miles, "osrm"
