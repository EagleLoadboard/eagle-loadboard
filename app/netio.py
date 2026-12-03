"""The only place the app makes outbound HTTP calls (read-only GETs to OpenStreetMap's public services).

Rules it enforces:
  * Nominatim / OSRM demo usage policy: identifying User-Agent, at most 1 request per second per host.
  * Graceful degradation: no network (or EAGLE_ONLINE=0) -> raises Offline immediately; after a failure the host is
    skipped for 60 s so pages never hang. Callers always have an offline fallback.
Nothing here sends user data anywhere except the text of an address being geocoded / two coordinates being routed.
"""
import json
import os
import threading
import time
import urllib.request

DEFAULT_UA = "EagleLoadBoardPrototype/0.2 (local dev prototype; contact: jeremy@eagle.local)"
MIN_INTERVAL = 1.0
COOLDOWN_AFTER_FAILURE = 60.0
TIMEOUT = float(os.environ.get("EAGLE_HTTP_TIMEOUT", "4"))

_lock = threading.Lock()
_last: dict = {}
_down_until: dict = {}
_sleep = time.sleep          # replaced in tests
_clock = time.monotonic


class Offline(Exception):
    pass


def online() -> bool:
    return os.environ.get("EAGLE_ONLINE", "1") != "0"


def user_agent() -> str:
    return os.environ.get("EAGLE_USER_AGENT", DEFAULT_UA)


def reset_state():
    _last.clear()
    _down_until.clear()


def get_json(url: str, host_key: str, min_interval: float = MIN_INTERVAL, timeout: float | None = None):
    if not online():
        raise Offline("EAGLE_ONLINE=0")
    if _clock() < _down_until.get(host_key, 0):
        raise Offline(f"{host_key} recently unreachable; using offline fallback")
    with _lock:                                   # serialize + throttle all calls to the same host
        wait = _last.get(host_key, -1e9) + min_interval - _clock()
        if wait > 0:
            _sleep(wait)
        _last[host_key] = _clock()
        req = urllib.request.Request(url, headers={"User-Agent": user_agent(), "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as r:
                return json.load(r)
        except Exception as e:
            _down_until[host_key] = _clock() + COOLDOWN_AFTER_FAILURE
            raise Offline(f"{host_key}: {type(e).__name__}") from e
