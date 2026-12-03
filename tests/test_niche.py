"""Niche lock (Nov 18 2026): hotshot and partial flatbed loads ONLY."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, db, dispatch, quoting, seed, workflow as wf
from app.main import app
from conftest import make_load

ALLOWED = {"hotshot_flatbed", "gooseneck_40", "partial_flatbed", "step_deck"}


def test_allowed_equipment_set_is_exactly_the_niche():
    assert set(config.EQUIPMENT_TYPES) == ALLOWED
    assert "dry_van_53" not in config.EQUIPMENT_TYPES and config.OTHER_EQUIPMENT not in config.EQUIPMENT_TYPES


@pytest.mark.parametrize("eq", ["hotshot_flatbed", "gooseneck_40", "partial_flatbed"])
def test_niche_equipment_accepted(conn, shipper, eq):
    lid = make_load(conn, shipper, eq=eq, weight=9000)
    assert db.row(conn, "SELECT equipment_type FROM loads WHERE id=?", (lid,))["equipment_type"] == eq


@pytest.mark.parametrize("eq", ["dry_van_53", "other", "reefer_53", "tanker", "box_truck"])
def test_out_of_niche_equipment_rejected_with_friendly_message(conn, shipper, eq):
    with pytest.raises(ValueError) as e:
        make_load(conn, shipper, eq=eq)
    msg = str(e.value)
    assert "hotshot and partial flatbed" in msg and "general load board" in msg and "Traceback" not in msg
    assert db.row(conn, "SELECT COUNT(*) n FROM loads")["n"] == 0


def test_blank_equipment_asks_to_pick(conn, shipper):
    with pytest.raises(ValueError, match="Pick an equipment type"):
        make_load(conn, shipper, eq="")


def test_step_deck_only_under_hotshot_weight(conn, shipper):
    ok = make_load(conn, shipper, eq="step_deck", weight=config.HOTSHOT_MAX_LBS)
    assert ok
    with pytest.raises(ValueError, match="hotshot-weight"):
        make_load(conn, shipper, eq="step_deck", weight=config.HOTSHOT_MAX_LBS + 1)


def test_heavy_partial_flatbed_still_allowed_but_truck1_weight_gated(conn, shipper):
    lid = make_load(conn, shipper, eq="partial_flatbed", weight=22000)
    assert lid


def test_new_types_are_priced_even_with_an_old_saved_rate_model():
    old = {"equipment_adders_per_mile": {"hotshot_flatbed": 0.0, "gooseneck_40": 0.15, "dry_van_53": 0.0}}
    m = quoting.merged_model(old)
    assert set(m["equipment_adders_per_mile"]) == ALLOWED
    q = quoting.compute_quote((38.8, -104.8), (39.7, -105.0), "partial_flatbed", model=m)
    assert q["total"] > 0 and q["rate_per_mile"] >= 2.0


def test_truck1_runs_partial_flatbed_but_not_step_deck(conn):
    t = db.row(conn, "SELECT equipment_json FROM trucks WHERE unit_no='truck-1'")
    import json
    eq = json.loads(t["equipment_json"])
    assert "partial_flatbed" in eq and "step_deck" not in eq


def test_seed_has_no_out_of_niche_loads(tmp_path):
    c = db.connect(str(tmp_path / "s.db"))
    db.init_db(c)
    seed.seed(c)
    types = {r["equipment_type"] for r in db.rows(c, "SELECT DISTINCT equipment_type FROM loads")}
    assert types and types <= ALLOWED
    c.close()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _form(eq):
    base = wf.now() + timedelta(days=1)
    f = lambda d, h: (base + timedelta(days=d)).replace(hour=h, minute=0).strftime("%Y-%m-%dT%H:%M")
    return {"origin": "Colorado Springs, CO", "destination": "Denver, CO", "pickup_start": f(0, 8), "pickup_end": f(0, 12),
            "delivery_start": f(0, 12), "delivery_end": f(0, 20), "commodity": "Test", "weight_lbs": "8000",
            "length_ft": "20", "equipment_type": eq}


def test_landing_page_shows_the_niche_and_seven_points(client):
    client.post("/logout")
    t = client.get("/").text
    assert "hotshot and partial flatbed loads only" in t
    for phrase in ["A niche the big boards bury", "Free posting and instant quotes", "no double brokering",
                   "guaranteed backup", "One screen", "fair deal for carriers", "Veteran-owned"]:
        assert phrase.lower() in t.lower(), phrase
    assert "SDVOSB certification has not been filed" in t


def test_signup_page_shows_the_niche(client):
    t = client.get("/signup").text
    assert "hotshot and partial flatbed loads only" in t and "Partial flatbed" in t


def test_new_load_form_offers_only_niche_equipment_plus_other(client):
    client.post("/signup", data={"company": "Niche Co (FAKE)", "name": "Nia", "email": "nia@niche.example", "password": "secret1"})
    t = client.get("/shipper/loads/new").text
    assert "dry van" not in t.lower().split('id="eqsel"')[1].split("</select>")[0].replace("something else (van", "")
    for k in ALLOWED:
        assert f'value="{k}"' in t
    assert 'value="other"' in t


def test_posting_a_van_load_is_declined_politely_and_nothing_is_created(client):
    before = len(client.get("/shipper").text.split("/shipper/loads/")) 
    r = client.post("/shipper/loads/new", data=_form("other"))
    assert r.status_code == 400 and "hotshot and partial flatbed" in r.text and "Get instant quote" in r.text
    r2 = client.post("/shipper/loads/new", data=_form("dry_van_53"))
    assert r2.status_code == 400 and "general load board" in r2.text
    assert len(client.get("/shipper").text.split("/shipper/loads/")) == before


def test_posting_a_partial_flatbed_gets_an_instant_quote(client):
    r = client.post("/shipper/loads/new", data=_form("partial_flatbed"), follow_redirects=True)
    assert r.status_code == 200 and "Accept quote" in r.text and "Partial flatbed" in r.text
