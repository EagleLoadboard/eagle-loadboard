from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app import dispatch, llm
from app.dispatch import Hos, TruckState

TZ = ZoneInfo("America/Boise")
NOW = datetime(2026, 11, 18, 9, 0, tzinfo=TZ)
FALCON, DENVER, CS = (38.9311, -104.6247), (39.7392, -104.9903), (38.8339, -104.8214)


def truck(lat_lng=FALCON, hos=None, equip=("gooseneck_40", "hotshot_flatbed"), cap=14000, deck=40, uid=1, name="truck-1"):
    return TruckState(uid, name, lat_lng[0], lat_lng[1], hos or Hos(9, 12, 58), NOW, list(equip), deck, cap)


def load(**kw):
    d = {"load_number": "EL-T", "origin_lat": CS[0], "origin_lng": CS[1], "origin_city": "Colorado Springs, CO",
         "dest_lat": DENVER[0], "dest_lng": DENVER[1], "dest_city": "Denver, CO", "equipment_type": "gooseneck_40",
         "weight_lbs": 9000, "length_ft": 20,
         "pickup_start": (NOW + timedelta(hours=3)).isoformat(), "pickup_end": (NOW + timedelta(hours=8)).isoformat(),
         "delivery_start": (NOW + timedelta(hours=6)).isoformat(), "delivery_end": (NOW + timedelta(hours=30)).isoformat()}
    d.update(kw)
    return d


def test_feasible_load_scores_between_0_and_100():
    r = dispatch.score_candidate(truck(), load(), NOW)
    assert r["feasible"] and 0 < r["score"] <= 100
    assert set(r["components"]) == {"hos", "deadhead", "timing", "equipment"}


def test_equipment_mismatch_is_hard_block():
    r = dispatch.score_candidate(truck(), load(equipment_type="dry_van_53"), NOW)
    assert not r["feasible"] and r["score"] == 0 and "equipment" in r["fail_reasons"][0]


def test_overweight_and_overlength_block():
    assert not dispatch.score_candidate(truck(), load(weight_lbs=20000), NOW)["feasible"]
    assert not dispatch.score_candidate(truck(), load(length_ft=45), NOW)["feasible"]


def test_exact_equipment_beats_compatible():
    a = dispatch.score_candidate(truck(equip=("gooseneck_40", "hotshot_flatbed")), load(), NOW)
    b = dispatch.score_candidate(truck(equip=("hotshot_flatbed", "gooseneck_40")), load(), NOW)
    assert a["components"]["equipment"] > b["components"]["equipment"]


def test_less_deadhead_scores_higher():
    near = dispatch.score_candidate(truck(CS), load(), NOW)
    far = dispatch.score_candidate(truck((40.5853, -105.0844)), load(), NOW)          # Fort Collins
    assert near["deadhead_miles"] < far["deadhead_miles"]
    assert near["components"]["deadhead"] > far["components"]["deadhead"]
    assert near["score"] > far["score"]


def test_cycle_exhausted_is_hard_block_and_never_overridden():
    r = dispatch.score_candidate(truck(hos=Hos(9, 12, 1.0)), load(), NOW)
    assert not r["feasible"] and r["score"] == 0
    assert any("HOS" in x for x in r["fail_reasons"])


def test_low_drive_hours_forces_rest_and_lowers_hos_score():
    # long haul: Colorado Springs -> Dallas needs > 9h drive; with 2h left it needs a 10h rest
    far = load(dest_lat=32.7767, dest_lng=-96.7970, dest_city="Dallas, TX",
               delivery_end=(NOW + timedelta(days=4)).isoformat())
    fresh = dispatch.score_candidate(truck(hos=Hos(11, 14, 60)), far, NOW)
    tired = dispatch.score_candidate(truck(hos=Hos(2, 3, 60)), far, NOW)
    assert tired["mandatory_rests"] > fresh["mandatory_rests"]
    assert tired["components"]["hos"] < fresh["components"]["hos"]


def test_missing_pickup_window_blocks():
    r = dispatch.score_candidate(truck(), load(pickup_start=(NOW - timedelta(hours=5)).isoformat(),
                                               pickup_end=(NOW - timedelta(hours=1)).isoformat()), NOW)
    assert not r["feasible"] and any("pickup window" in x for x in r["fail_reasons"])


def test_missing_delivery_window_blocks():
    r = dispatch.score_candidate(truck(), load(delivery_end=(NOW + timedelta(hours=4)).isoformat()), NOW)
    assert not r["feasible"] and any("delivery window" in x for x in r["fail_reasons"])


def test_long_wait_reduces_timing_score():
    soon = dispatch.score_candidate(truck(CS), load(pickup_start=(NOW + timedelta(hours=1)).isoformat()), NOW)
    late = dispatch.score_candidate(truck(CS), load(pickup_start=(NOW + timedelta(hours=7)).isoformat()), NOW)
    assert late["wait_hours"] > soon["wait_hours"]
    assert late["components"]["timing"] < soon["components"]["timing"]


def test_rank_puts_feasible_first_and_best_score_first():
    t1, t2 = truck(CS), truck((40.5853, -105.0844), uid=2, name="truck-2")
    t3 = truck(CS, equip=("hotshot_flatbed",), uid=3, name="truck-3")           # can't run gooseneck_40
    ranked = dispatch.rank_trucks([t3, t2, t1], load(), NOW)
    assert [r["unit_no"] for r in ranked] == ["truck-1", "truck-2", "truck-3"]
    assert not ranked[-1]["feasible"]


def test_weights_sum_to_one():
    assert abs(sum(dispatch.config.DEFAULT_DISPATCH_MODEL["weights"].values()) - 1) < 1e-9


def test_out_of_profile_reasons():
    assert dispatch.out_of_profile({"width_ft": 8}) == []
    assert any("wider" in x for x in dispatch.out_of_profile({"width_ft": 9.5}))
    assert "hazmat" in dispatch.out_of_profile({"hazmat": 1})


def test_rule_explanation_mentions_key_facts():
    ranked = dispatch.rank_trucks([truck(CS), truck(CS, equip=("hotshot_flatbed",), uid=2, name="truck-2")], load(), NOW)
    txt = dispatch.rule_explanation(load(), ranked[0], ranked)
    assert "truck-1" in txt and "Deadhead" in txt and "Runner-up truck-2" in txt
    assert "cannot" in dispatch.rule_explanation(load(), ranked[1], ranked)


def test_llm_falls_back_to_rules_without_key(monkeypatch):
    for k in ("EAGLE_LLM_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("EAGLE_LLM_DISABLE", raising=False)
    assert llm.available() is False
    cand = dispatch.score_candidate(truck(), load(), NOW)
    assert llm.explain(load(), cand, "fallback text") == ("fallback text", "rules")


def test_llm_used_when_key_present_and_falls_back_on_error(monkeypatch):
    monkeypatch.delenv("EAGLE_LLM_DISABLE", raising=False)
    monkeypatch.setenv("EAGLE_LLM_API_KEY", "test-key")
    monkeypatch.setenv("EAGLE_LLM_BASE_URL", "http://127.0.0.1:9")       # nothing listens -> error -> fallback
    assert llm.available()
    cand = dispatch.score_candidate(truck(), load(), NOW)
    assert llm.explain(load(), cand, "fallback text", timeout=1) == ("fallback text", "rules")
