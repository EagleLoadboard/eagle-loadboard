import pytest

from app import config, quoting
from app.geo import GeocodeError, geocode, haversine_miles, road_miles

CS, DEN, DAL = (38.8339, -104.8214), (39.7392, -104.9903), (32.7767, -96.7970)


def test_haversine_known_distance():
    # Colorado Springs -> Denver is ~ 63 straight-line miles
    assert 60 < haversine_miles(*CS, *DEN) < 67
    assert haversine_miles(*CS, *CS) == 0


def test_road_factor_applied():
    assert road_miles(*CS, *DEN, 1.2) == pytest.approx(haversine_miles(*CS, *DEN) * 1.2, abs=0.1)


def test_geocode_variants():
    assert geocode("colorado springs, co")[0] == "Colorado Springs, CO"
    assert geocode("Falcon")[0] == "Falcon, CO"
    assert geocode("39.5, -105.0")[1:] == (39.5, -105.0)
    with pytest.raises(GeocodeError):
        geocode("Atlantis, ZZ")


def test_per_mile_line_haul_and_fsc():
    m = quoting.merged_model({"minimum_charge": 0, "diesel_price": 3.5, "deadhead_free_miles": 0})
    q = quoting.compute_quote(CS, DAL, "hotshot_flatbed", model=m)
    assert q["line_haul"] == pytest.approx(q["miles_loaded"] * 2.60, abs=0.01)
    assert q["fuel_surcharge"] == 0                       # diesel at baseline -> no FSC
    assert q["total"] == pytest.approx(q["line_haul"], abs=0.01)


def test_fuel_surcharge_scales_with_diesel():
    m = quoting.merged_model({"diesel_price": 4.60, "fsc_baseline_price": 3.50, "fsc_mpg": 11.0})
    assert quoting.fuel_surcharge_per_mile(m) == pytest.approx(0.1, abs=1e-4)
    q = quoting.compute_quote(CS, DAL, "hotshot_flatbed", model=m)
    assert q["fuel_surcharge"] == pytest.approx(q["miles_loaded"] * 0.1, abs=0.02)


def test_two_dollar_minimum_per_mile_cannot_be_configured_away():
    m = quoting.merged_model({"rate_per_mile": 1.10, "min_rate_per_mile": 0.50})
    assert m["min_rate_per_mile"] == 2.00
    q = quoting.compute_quote(CS, DAL, "hotshot_flatbed", model=m)
    assert q["rate_per_mile"] == 2.00 and q["rate_floor_applied"] is True
    assert q["line_haul"] >= q["miles_loaded"] * 2.00 - 0.01


def test_total_always_at_least_two_dollars_per_loaded_mile_for_long_haul():
    for dest in [DAL, (41.14, -104.82), (35.08, -106.65)]:
        q = quoting.compute_quote(CS, dest, "gooseneck_40", model=quoting.merged_model({"rate_per_mile": 1.5}))
        assert q["total"] / q["miles_loaded"] >= 2.00


def test_minimum_charge_applies_to_short_hauls():
    q = quoting.compute_quote(CS, (38.90, -104.80), "hotshot_flatbed")
    assert q["minimum_applied"] and q["total"] == config.DEFAULT_RATE_MODEL["minimum_charge"]
    assert q["total_cents"] == 35000


def test_deadhead_free_miles_and_billing():
    m = quoting.merged_model({"minimum_charge": 0, "deadhead_free_miles": 25, "deadhead_rate_per_mile": 1.0})
    near = quoting.compute_quote(CS, DEN, "hotshot_flatbed", deadhead_from=(38.85, -104.80), model=m)   # a couple miles
    far = quoting.compute_quote(CS, DEN, "hotshot_flatbed", deadhead_from=(40.5853, -105.0844), model=m)  # Fort Collins
    assert near["deadhead"] == 0
    assert far["miles_deadhead"] > 100
    assert far["deadhead"] == pytest.approx(far["miles_deadhead_billable"] * 1.0, abs=0.01)
    assert far["total"] > near["total"]


def test_accessorials_and_extra_stops_multiply():
    m = quoting.merged_model({"minimum_charge": 0})
    base = quoting.compute_quote(CS, DAL, "hotshot_flatbed", model=m)["total"]
    q = quoting.compute_quote(CS, DAL, "hotshot_flatbed", {"tarp": 1, "extra_stop": 2, "bogus": 5}, model=m)
    assert q["accessorials_total"] == 100 + 2 * 125
    assert q["total"] == pytest.approx(base + 350, abs=0.01)
    assert [a["code"] for a in q["accessorials"]] == ["tarp", "extra_stop"]


def test_equipment_adder():
    m = quoting.merged_model({"minimum_charge": 0})
    a = quoting.compute_quote(CS, DAL, "hotshot_flatbed", model=m)["rate_per_mile"]
    b = quoting.compute_quote(CS, DAL, "gooseneck_40", model=m)["rate_per_mile"]
    assert b == pytest.approx(a + 0.15)


def test_margin_uses_cost_model():
    q = quoting.compute_quote(CS, DAL, "hotshot_flatbed", deadhead_from=CS)
    assert 0 < q["margin_pct"] < 100 and q["est_cost_cents"] > 0
