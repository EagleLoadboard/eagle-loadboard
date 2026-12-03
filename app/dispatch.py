"""Dispatch scoring: HOS hours remaining, deadhead, timing fit, equipment fit.

Hard gates (score 0, never recommended): equipment/weight/length mismatch, HOS cycle exhausted,
would miss the pickup or delivery window. HOS violations are never overridden.
Soft score = 100 * sum(weight_i * component_i), components in [0,1].
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import config
from .geo import road_miles


@dataclass
class Hos:
    drive_rem_h: float = 11.0
    shift_rem_h: float = 14.0
    cycle_rem_h: float = 70.0


@dataclass
class TruckState:
    truck_id: int
    unit_no: str
    lat: float
    lng: float
    hos: Hos
    available_at: datetime
    equipment: list
    deck_length_ft: float
    capacity_lbs: int
    operating_mode: str = "LEASED_ON"
    note: str = ""           # e.g. "after load L-1003"


def _model(cfg=None):
    m = dict(config.DEFAULT_DISPATCH_MODEL)
    m["weights"] = dict(config.DEFAULT_DISPATCH_MODEL["weights"])
    if cfg:
        for k, v in cfg.items():
            m[k] = v
    return m


class _Sim:
    """Tiny HOS clock simulator (property-carrying driver: 11h drive / 14h shift / 70h cycle, 10h reset)."""

    def __init__(self, t, hos: Hos, cycle_total):
        self.t, self.dr, self.sr, self.cr = t, hos.drive_rem_h, hos.shift_rem_h, hos.cycle_rem_h
        self.resets = 0
        self.cycle_exhausted = False
        self.cycle_total = cycle_total

    def drive(self, hours):
        while hours > 1e-9:
            avail = min(self.dr, self.sr, self.cr)
            if avail <= 1e-9:
                if self.cr <= 1e-9:
                    self.cycle_exhausted = True
                    return
                self.reset()
                continue
            d = min(hours, avail)
            self.t += timedelta(hours=d)
            self.dr -= d; self.sr -= d; self.cr -= d
            hours -= d

    def onduty(self, hours):
        self.t += timedelta(hours=hours)
        self.sr = max(0.0, self.sr - hours)
        self.cr -= hours
        if self.cr < 0:
            self.cycle_exhausted = True

    def reset(self):
        self.t += timedelta(hours=10)
        self.dr, self.sr = 11.0, 14.0
        self.resets += 1

    def wait_until(self, target):
        if target <= self.t:
            return 0.0
        w = (target - self.t).total_seconds() / 3600
        if w >= 10:                       # long wait doubles as a 10h reset
            self.t = target
            self.dr, self.sr = 11.0, 14.0
        else:
            self.t = target
            self.sr = max(0.0, self.sr - w)
        return w


def _dt(s):
    return datetime.fromisoformat(s) if isinstance(s, str) else s


def out_of_profile(load, cfg=None) -> list:
    """Reasons the load needs a human regardless of dollars."""
    m = _model(cfg)
    r = []
    if load.get("hazmat"):
        r.append("hazmat")
    if (load.get("width_ft") or 0) > m["max_cargo_width_ft"]:
        r.append(f"cargo wider than {m['max_cargo_width_ft']} ft")
    if (load.get("height_ft") or 0) > m["max_cargo_height_ft"]:
        r.append(f"cargo taller than {m['max_cargo_height_ft']} ft")
    return r


def score_candidate(truck: TruckState, load: dict, now: datetime, cfg=None, road_factor=1.2) -> dict:
    m = _model(cfg)
    w = m["weights"]
    speed = m["avg_speed_mph"]
    reasons_fail, notes = [], []

    # ---- equipment fit (hard gate) ----
    eq_type = load["equipment_type"]
    eq_ok = eq_type in truck.equipment
    if not eq_ok:
        reasons_fail.append(f"equipment: {truck.unit_no} cannot run {eq_type}")
    if (load.get("weight_lbs") or 0) > truck.capacity_lbs:
        eq_ok = False
        reasons_fail.append(f"weight {load['weight_lbs']:,} lb exceeds {truck.unit_no} capacity {truck.capacity_lbs:,} lb")
    if (load.get("length_ft") or 0) > truck.deck_length_ft:
        eq_ok = False
        reasons_fail.append(f"cargo {load['length_ft']:g} ft longer than {truck.deck_length_ft:g} ft deck")
    equipment_score = 0.0
    if eq_ok:
        equipment_score = 1.0 if (truck.equipment and truck.equipment[0] == eq_type) else 0.8
        if (load.get("weight_lbs") or 0) > 0.9 * truck.capacity_lbs:
            equipment_score -= 0.2
            notes.append("weight within 10% of capacity")

    # ---- trip simulation ----
    deadhead = road_miles(truck.lat, truck.lng, load["origin_lat"], load["origin_lng"], road_factor)
    loaded = road_miles(load["origin_lat"], load["origin_lng"], load["dest_lat"], load["dest_lng"], road_factor)
    start = max(now, truck.available_at)
    sim = _Sim(start, truck.hos, m["cycle_total_hours"])
    sim.drive(deadhead / speed)
    eta_pickup = sim.t
    p_start, p_end = _dt(load["pickup_start"]), _dt(load["pickup_end"])
    wait_h = 0.0
    timing_ok = True
    if eta_pickup > p_end:
        timing_ok = False
        reasons_fail.append(f"timing: earliest arrival {eta_pickup:%a %b %d %H:%M} is after the pickup window closes ({p_end:%a %b %d %H:%M})")
    else:
        wait_h = sim.wait_until(p_start)
    sim.onduty(m["stop_onduty_hours"])
    pickup_done = sim.t
    sim.drive(loaded / speed)
    eta_delivery = sim.t
    d_end = _dt(load["delivery_end"])
    if timing_ok and eta_delivery > d_end:
        timing_ok = False
        reasons_fail.append(f"timing: ETA {eta_delivery:%a %b %d %H:%M} misses delivery window ({d_end:%a %b %d %H:%M})")
    sim.onduty(m["stop_onduty_hours"])
    hos_ok = not sim.cycle_exhausted
    if not hos_ok:
        reasons_fail.append("HOS: 70-hour cycle would be exhausted (34-hour restart needed). HOS is never overridden.")

    # ---- component scores ----
    hos_score = 0.0
    if hos_ok:
        cycle_after = max(0.0, sim.cr)
        hos_score = max(0.0, 1 - 0.3 * sim.resets) * (0.8 + 0.2 * min(1.0, cycle_after / m["cycle_total_hours"]))
        if sim.resets:
            notes.append(f"needs {sim.resets} mandatory 10-hr rest(s) en route")
    dh_abs = 1 - min(1.0, deadhead / m["max_deadhead_miles"])
    dh_ratio = 1 - (deadhead / (deadhead + loaded) if (deadhead + loaded) else 0)
    deadhead_score = 0.5 * dh_abs + 0.5 * dh_ratio
    timing_score = 0.0
    if timing_ok:
        timing_score = 1.0
        if wait_h > 0:
            timing_score -= min(0.5, wait_h / 24)
            notes.append(f"truck would wait ~{wait_h:.1f} h for the pickup window")
        slack = (p_end - eta_pickup).total_seconds() / 3600
        if slack < 1:
            timing_score -= 0.3
            notes.append("arrives within the last hour of the pickup window")
        timing_score = max(0.0, timing_score)

    comps = {"hos": round(hos_score, 3), "deadhead": round(deadhead_score, 3),
             "timing": round(timing_score, 3), "equipment": round(max(0.0, equipment_score), 3)}
    feasible = eq_ok and hos_ok and timing_ok
    total = round(100 * sum(w[k] * comps[k] for k in comps), 1) if feasible else 0.0
    return {
        "truck_id": truck.truck_id, "unit_no": truck.unit_no, "feasible": feasible, "score": total,
        "components": comps, "weights": w, "fail_reasons": reasons_fail, "notes": notes,
        "deadhead_miles": deadhead, "loaded_miles": loaded, "wait_hours": round(wait_h, 1),
        "mandatory_rests": sim.resets,
        "eta_pickup": eta_pickup.isoformat(timespec="minutes"), "eta_delivery": eta_delivery.isoformat(timespec="minutes"),
        "pickup_done": pickup_done.isoformat(timespec="minutes"),
        "hos_start": {"drive": truck.hos.drive_rem_h, "shift": truck.hos.shift_rem_h, "cycle": truck.hos.cycle_rem_h},
        "truck_note": truck.note, "operating_mode": truck.operating_mode,
    }


def rank_trucks(trucks, load, now, cfg=None, road_factor=1.2):
    res = [score_candidate(t, load, now, cfg, road_factor) for t in trucks]
    res.sort(key=lambda r: (not r["feasible"], -r["score"]))
    return res


def rule_explanation(load, cand, rank_list=None) -> str:
    """Deterministic explanation of a recommendation."""
    num = load.get("load_number", "load")
    if not cand["feasible"]:
        return f"{cand['unit_no']} cannot take {num}: " + "; ".join(cand["fail_reasons"]) + "."
    c = cand["components"]
    best = max(c, key=c.get)
    parts = [f"{cand['unit_no']} scores {cand['score']:.0f}/100 for {num}.",
             f"Deadhead is {cand['deadhead_miles']:.0f} mi to pickup then {cand['loaded_miles']:.0f} loaded mi.",
             f"ETA to pickup {datetime.fromisoformat(cand['eta_pickup']):%a %b %d %H:%M} (window fit {c['timing']*100:.0f}%).",
             f"HOS: {cand['hos_start']['drive']:.1f} h drive / {cand['hos_start']['cycle']:.1f} h cycle left at start, "
             f"{cand['mandatory_rests']} mandatory rest(s) needed.",
             f"Equipment fit {c['equipment']*100:.0f}%. Strongest factor: {best}."]
    if cand["notes"]:
        parts.append("Watch: " + "; ".join(cand["notes"]) + ".")
    others = [r for r in (rank_list or []) if r["truck_id"] != cand["truck_id"]]
    if others:
        o = others[0]
        parts.append(f"Runner-up {o['unit_no']}: " + (f"{o['score']:.0f}/100." if o["feasible"] else "not feasible (" + o["fail_reasons"][0] + ")."))
    return " ".join(parts)
