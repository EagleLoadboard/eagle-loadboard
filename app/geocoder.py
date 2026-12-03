"""Geocoding: coordinates -> built-in 'City, ST' list -> SQLite cache -> Nominatim (throttled, UA) -> bare-city fallback.

Exact 'City, ST' gazetteer matches never hit the network (fast + deterministic). Street addresses and other places
try Nominatim; every answer (including 'not found') is cached so the same query is never sent twice.
"""
import re
import urllib.parse
from datetime import datetime, timedelta

from . import geo, netio
from .db import now_iso

NOMINATIM = "https://nominatim.openstreetmap.org/search"
NEG_TTL = timedelta(hours=24)


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def _label(text: str) -> str:
    t = re.sub(r"\s+", " ", text.strip())
    return t if len(t) <= 110 else t[:107] + "..."


def geocode_ex(text: str, conn=None) -> dict:
    """Returns {label, lat, lng, source} with source in coords|gazetteer|cache|nominatim|gazetteer-fallback."""
    t = (text or "").strip()
    if not t:
        raise geo.GeocodeError("Location is required")
    if re.fullmatch(r"\s*-?\d{1,3}(?:\.\d+)?\s*,\s*-?\d{1,3}(?:\.\d+)?\s*", t):
        label, la, lo = geo.geocode(t)
        return {"label": label, "lat": la, "lng": lo, "source": "coords"}
    key = _norm(t)
    if key in geo.GAZETTEER:
        label, la, lo = geo.GAZETTEER[key]
        return {"label": label, "lat": la, "lng": lo, "source": "gazetteer"}
    if conn is not None:
        r = conn.execute("SELECT * FROM geocode_cache WHERE query=?", (key,)).fetchone()
        if r:
            if r["found"]:
                return {"label": r["label"], "lat": r["lat"], "lng": r["lng"], "source": "cache"}
            if datetime.fromisoformat(r["ts"]) > datetime.now().astimezone() - NEG_TTL:
                return _fallback(t, "no match (cached)")
    try:
        q = urllib.parse.urlencode({"q": t, "format": "jsonv2", "limit": 1, "countrycodes": "us"})
        data = netio.get_json(f"{NOMINATIM}?{q}", "nominatim")
    except netio.Offline:
        return _fallback(t, "offline")
    if data:
        hit = {"label": _label(t), "lat": float(data[0]["lat"]), "lng": float(data[0]["lon"]), "source": "nominatim"}
        if conn is not None:
            conn.execute("INSERT OR REPLACE INTO geocode_cache(query,label,lat,lng,source,found,ts) VALUES(?,?,?,?,?,1,?)",
                         (key, hit["label"], hit["lat"], hit["lng"], "nominatim", now_iso()))
        return hit
    if conn is not None:
        conn.execute("INSERT OR REPLACE INTO geocode_cache(query,label,lat,lng,source,found,ts) VALUES(?,?,?,?,?,0,?)",
                     (key, None, None, None, "nominatim", now_iso()))
    return _fallback(t, "no match")


def _fallback(text, why):
    try:
        label, la, lo = geo.geocode(text)             # bare city name from the built-in list
    except geo.GeocodeError:
        raise geo.GeocodeError(f"Couldn't find '{text}' ({why}). Try 'City, ST', a full street address, or 'lat,lng'.")
    return {"label": label, "lat": la, "lng": lo, "source": "gazetteer-fallback"}


def geocode(text, conn=None):
    r = geocode_ex(text, conn)
    return r["label"], r["lat"], r["lng"]
