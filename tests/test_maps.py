import urllib.request

import pytest

from app import db, geo, geocoder, netio, quoting, routing, workflow as wf
from tests.conftest import login, make_load


@pytest.fixture(autouse=True)
def clean_netio(monkeypatch):
    netio.reset_state()
    yield
    netio.reset_state()


class FakeResp:
    def __init__(self, payload):
        import json
        self.b = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def read(self, *a):
        return self.b


# ---------------------------------------------------------------- netio: usage policy + degradation
def test_requests_are_throttled_and_carry_a_user_agent(monkeypatch):
    monkeypatch.setenv("EAGLE_ONLINE", "1")
    sleeps, seen, t = [], [], [100.0]
    monkeypatch.setattr(netio, "_clock", lambda: t[0])
    monkeypatch.setattr(netio, "_sleep", lambda s: (sleeps.append(s), t.__setitem__(0, t[0] + s)))

    def fake_open(req, timeout=None):
        seen.append(req)
        return FakeResp({"ok": 1})
    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    netio.get_json("https://nominatim.example/search?q=a", "nominatim")
    netio.get_json("https://nominatim.example/search?q=b", "nominatim")
    netio.get_json("https://osrm.example/route", "osrm")                       # different host: not delayed
    assert len(seen) == 3 and len(sleeps) == 1 and sleeps[0] == pytest.approx(1.0)
    assert "EagleLoadBoardPrototype" in seen[0].get_header("User-agent")


def test_user_agent_can_be_overridden(monkeypatch):
    monkeypatch.setenv("EAGLE_USER_AGENT", "MyApp/1 (me@example.test)")
    assert netio.user_agent() == "MyApp/1 (me@example.test)"


def test_offline_flag_makes_no_calls(monkeypatch):
    monkeypatch.setenv("EAGLE_ONLINE", "0")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("network used"))
    with pytest.raises(netio.Offline):
        netio.get_json("https://x.example", "x")


def test_failure_trips_a_cooldown_so_pages_dont_hang(monkeypatch):
    monkeypatch.setenv("EAGLE_ONLINE", "1")
    monkeypatch.setattr(netio, "_sleep", lambda s: None)
    calls = []

    def fail(req, timeout=None):
        calls.append(1)
        raise OSError("network unreachable")
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(netio.Offline):
        netio.get_json("https://x.example", "x")
    with pytest.raises(netio.Offline):
        netio.get_json("https://x.example", "x")
    assert len(calls) == 1                                                     # second call short-circuited


# ---------------------------------------------------------------- geocoding
def test_gazetteer_hit_never_uses_network(conn, monkeypatch):
    monkeypatch.setattr(netio, "get_json", lambda *a, **k: pytest.fail("network used"))
    r = geocoder.geocode_ex("Colorado Springs, CO", conn)
    assert r["source"] == "gazetteer" and r["label"] == "Colorado Springs, CO"


def test_nominatim_result_is_cached_and_not_asked_twice(conn, monkeypatch):
    calls = []

    def fake(url, host, **k):
        calls.append((url, host))
        return [{"lat": "38.8", "lon": "-104.7"}]
    monkeypatch.setattr(netio, "get_json", fake)
    a = geocoder.geocode_ex("1234 Fake Rd, Colorado Springs, CO", conn)
    b = geocoder.geocode_ex("  1234  fake rd, colorado springs, co ", conn)
    assert a["source"] == "nominatim" and b["source"] == "cache" and (b["lat"], b["lng"]) == (38.8, -104.7)
    assert len(calls) == 1 and calls[0][1] == "nominatim" and "countrycodes=us" in calls[0][0] and "format=jsonv2" in calls[0][0]


def test_no_match_is_cached_negatively(conn, monkeypatch):
    calls = []
    monkeypatch.setattr(netio, "get_json", lambda *a, **k: calls.append(1) or [])
    for _ in range(2):
        with pytest.raises(geo.GeocodeError):
            geocoder.geocode_ex("Zzyzx Nowhere Lane 99", conn)
    assert len(calls) == 1


def test_offline_falls_back_to_builtin_city_list(conn, monkeypatch):
    def down(*a, **k):
        raise netio.Offline("down")
    monkeypatch.setattr(netio, "get_json", down)
    r = geocoder.geocode_ex("Falcon", conn)                                    # bare city name: only the fallback knows it
    assert r["source"] == "gazetteer-fallback" and r["label"] == "Falcon, CO"
    with pytest.raises(geo.GeocodeError, match="find"):
        geocoder.geocode_ex("99 Unknown Street, Nowhere", conn)
    assert geocoder.geocode_ex("39.5, -105.0", conn)["source"] == "coords"
    assert db.row(conn, "SELECT COUNT(*) n FROM geocode_cache")["n"] == 0      # failures to reach the network aren't cached


def test_load_form_accepts_street_address_via_geocoder(conn, shipper, monkeypatch):
    monkeypatch.setattr(netio, "get_json", lambda *a, **k: [{"lat": "39.7", "lon": "-104.9"}])
    lid = make_load(conn, shipper, origin="500 Fake Blvd, Denver, CO", dest="Colorado Springs, CO")
    L = db.row(conn, "SELECT * FROM loads WHERE id=?", (lid,))
    assert L["origin_city"] == "500 Fake Blvd, Denver, CO" and L["origin_lat"] == 39.7


# ---------------------------------------------------------------- routing
def test_osrm_miles_used_and_cached(conn, monkeypatch):
    calls = []
    monkeypatch.setattr(netio, "get_json", lambda url, host, **k: calls.append(url) or {"code": "Ok", "routes": [{"distance": 110884}]})
    a, b = (38.8339, -104.8214), (39.7392, -104.9903)
    assert routing.road_miles(a, b, 1.2, conn) == (68.9, "osrm")
    assert routing.road_miles(a, b, 1.2, conn) == (68.9, "cache")
    assert len(calls) == 1 and "-104.82140,38.83390;-104.99030,39.73920" in calls[0]


def test_routing_falls_back_to_haversine(conn, monkeypatch):
    def down(*a, **k):
        raise netio.Offline("x")
    monkeypatch.setattr(netio, "get_json", down)
    a, b = (38.8339, -104.8214), (39.7392, -104.9903)
    miles, src = routing.road_miles(a, b, 1.2, conn)
    assert src == "haversine" and miles == geo.road_miles(*a, *b, 1.2)
    monkeypatch.setattr(netio, "get_json", lambda *a, **k: {"code": "NoRoute"})
    assert routing.road_miles(a, b, 1.2, conn)[1] == "haversine"
    monkeypatch.setattr(netio, "get_json", lambda *a, **k: {"code": "Ok", "routes": []})
    assert routing.road_miles(a, b, 1.2, conn)[1] == "haversine"


def test_quote_records_distance_source(conn, shipper, monkeypatch):
    lid = make_load(conn, shipper)
    q = db.row(conn, "SELECT breakdown_json FROM quotes WHERE load_id=?", (lid,))
    import json
    assert json.loads(q["breakdown_json"])["distance_source"] == "haversine"            # offline in tests
    monkeypatch.setattr(netio, "get_json", lambda *a, **k: {"code": "Ok", "routes": [{"distance": 160934}]})   # 100.0 mi
    lid2 = make_load(conn, shipper, dest="Pueblo, CO")
    b = json.loads(db.row(conn, "SELECT breakdown_json FROM quotes WHERE load_id=?", (lid2,))["breakdown_json"])
    assert b["distance_source"] == "osrm" and b["miles_loaded"] == 100.0
    m = quoting.merged_model()
    q2 = quoting.compute_quote((38.8, -104.8), (39.7, -105.0), "hotshot_flatbed", model=m,
                               distance_fn=lambda a, b: (50.0, "osrm") if a == (38.8, -104.8) else (10.0, "haversine"),
                               deadhead_from=(38.0, -104.0))
    assert q2["distance_source"] == "mixed"


# ---------------------------------------------------------------- map UI
def test_leaflet_is_vendored_and_pages_have_maps(fresh_client):
    c = fresh_client
    assert c.get("/static/vendor/leaflet/leaflet.js").status_code == 200
    assert c.get("/static/vendor/leaflet/leaflet.css").status_code == 200
    login(c, "jeremy@eagle.local")
    load = c.get("/staff/loads/1").text
    assert 'id="lmap"' in load and "leaflet.js" in load and "EagleMap.init" in load and "Pickup: Colorado Springs, CO" in load
    assert "truck-1 (ELD)" in load                                                   # assigned truck shows on the map
    disp = c.get("/staff/dispatch").text
    assert 'id="dmap"' in disp and "EL-1002 pickup" in disp and "truck-2 (ELD)" in disp
    assert "tile.openstreetmap.org" in open("app/static/map.js").read() and "tileerror" in open("app/static/map.js").read()
    login(c, "dispatch@acme-fake.example.test")
    assert 'id="lmap"' in c.get("/shipper/loads/1").text


def test_load_map_payload(conn, shipper):
    from tests.conftest import dispatched_load
    lid = dispatched_load(conn, shipper)
    m = wf.load_map(conn, db.row(conn, "SELECT * FROM loads WHERE id=?", (lid,)))
    assert [p["kind"] for p in m["points"]] == ["origin", "dest", "truck"] and len(m["lines"]) == 1
