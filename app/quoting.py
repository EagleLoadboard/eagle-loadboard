"""Instant quote engine. Pure functions; rates come from a configurable model dict.

total = max(minimum_charge,
            loaded_miles * max(rate_per_mile + equipment_adder, min_rate_per_mile)   # line haul
          + billable_deadhead_miles * deadhead_rate                                    # deadhead
          + (loaded+billable deadhead miles) * fuel_surcharge_per_mile                 # FSC
          + accessorials)
Distances: haversine * road_factor. No maps API.
"""
import copy

from . import config
from .geo import road_miles


def merged_model(overrides: dict | None = None) -> dict:
    m = copy.deepcopy(config.DEFAULT_RATE_MODEL)
    for k, v in (overrides or {}).items():
        if k == "equipment_adders_per_mile" and isinstance(v, dict):
            # keep new equipment types visible/priced even when an older saved model lacks them
            m[k] = {eq: float(v.get(eq, d)) for eq, d in m[k].items()}
            continue
        m[k] = v
    # the $2/mi floor can never be configured away
    m["min_rate_per_mile"] = max(float(m["min_rate_per_mile"]), 2.00)
    return m


def cents(x: float) -> int:
    return int(round(x * 100))


def fuel_surcharge_per_mile(model) -> float:
    return round(max(0.0, (model["diesel_price"] - model["fsc_baseline_price"]) / model["fsc_mpg"]), 4)


def compute_quote(origin, dest, equipment_type, accessorials: dict | None = None, deadhead_from=None,
                  model: dict | None = None, distance_fn=None) -> dict:
    """origin/dest/deadhead_from are (lat, lng). accessorials: {code: qty_or_bool}.
    distance_fn(a, b) -> (miles, source); default is haversine x road factor (offline)."""
    m = model or merged_model()
    distance_fn = distance_fn or (lambda a, b: (road_miles(*a, *b, m["road_factor"]), "haversine"))
    loaded, src1 = distance_fn(origin, dest)
    if deadhead_from:
        dh_raw, src2 = distance_fn(deadhead_from, origin)
    else:
        dh_raw, src2 = 0.0, src1
    sources = {src1, src2}
    # only OSRM answers are ever cached, so "cache" means OSRM miles
    dist_src = "osrm" if sources <= {"osrm", "cache"} else ("haversine" if sources == {"haversine"} else "mixed")
    dh_billable = max(0.0, dh_raw - m["deadhead_free_miles"])

    adder = m["equipment_adders_per_mile"].get(equipment_type, 0.0)
    rate = max(m["rate_per_mile"] + adder, m["min_rate_per_mile"])
    line_haul = loaded * rate
    deadhead = dh_billable * m["deadhead_rate_per_mile"]
    fsc_pm = fuel_surcharge_per_mile(m)
    fsc = (loaded + dh_billable) * fsc_pm

    acc_lines, acc_total = [], 0.0
    for code, qty in (accessorials or {}).items():
        spec = m["accessorials"].get(code)
        if not spec or not qty:
            continue
        label, amt, per_unit = spec
        n = int(qty) if per_unit else 1
        if n <= 0:
            continue
        acc_lines.append({"code": code, "label": label + (f" x{n}" if per_unit and n > 1 else ""), "amount": round(amt * n, 2)})
        acc_total += amt * n

    subtotal = line_haul + deadhead + fsc + acc_total
    min_applied = subtotal < m["minimum_charge"]
    total = max(subtotal, m["minimum_charge"])
    est_cost = (loaded + dh_raw) * m["cost_per_mile"]
    total_c = cents(total)
    return {
        "distance_source": dist_src, "miles_loaded": loaded, "miles_deadhead": dh_raw, "miles_deadhead_billable": round(dh_billable, 1),
        "rate_per_mile": round(rate, 4), "rate_floor_applied": (m["rate_per_mile"] + adder) < m["min_rate_per_mile"],
        "line_haul": round(line_haul, 2), "deadhead": round(deadhead, 2),
        "fuel_surcharge": round(fsc, 2), "fuel_surcharge_per_mile": fsc_pm,
        "accessorials": acc_lines, "accessorials_total": round(acc_total, 2),
        "subtotal": round(subtotal, 2), "minimum_charge": m["minimum_charge"], "minimum_applied": min_applied,
        "total": round(total, 2), "total_cents": total_c,
        "all_in_per_loaded_mile": round(total / loaded, 2) if loaded else None,
        "est_cost_cents": cents(est_cost),
        "margin_pct": round((total - est_cost) / total * 100, 1) if total else 0.0,
    }
