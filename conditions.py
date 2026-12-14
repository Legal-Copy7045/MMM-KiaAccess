"""Semantic vehicle conditions - Python port of core/conditions.js.

Kept deliberately line-for-line with the JS so the two stay in sync; the
fixtures/ corpus is run through both in CI (test/contract_test.py and
test/contract.test.js) to catch drift.

    evaluate(state, cfg, prev) -> {"conditions": [...], "meta": {"charging": ...}}

`state` is a buildState()-style dict, `cfg` is the notifications config, `prev`
is {reason: bool, "_charging": bool|None} from the previous tick.
"""
from __future__ import annotations

import math
import time

CORNER = {"FL": "Front-left", "FR": "Front-right", "RL": "Rear-left", "RR": "Rear-right"}
CORNERS = ["FL", "FR", "RL", "RR"]

CHECK_DEFAULTS = {
    "evBatteryLow": {"enabled": True, "level": "warning", "belowPct": 20, "clearPct": 25},
    "evBatteryCritical": {"enabled": True, "level": "critical", "belowPct": 8, "clearPct": 12},
    "battery12vLow": {"enabled": True, "level": "warning", "belowPct": 55, "clearPct": 60},
    "battery12vCritical": {"enabled": True, "level": "critical", "belowPct": 40, "clearPct": 45},
    "battery12vDrain": {"enabled": True, "level": "warning", "dropPct": 8, "overHours": 12},
    "vehicleFault": {"enabled": True, "level": "critical"},
    "otpExpiring": {"enabled": True, "level": "warning"},
    "unlocked": {"enabled": True, "level": "warning"},
    "doorOpen": {"enabled": True, "level": "warning"},
    "windowOpen": {"enabled": True, "level": "warning"},
    "hoodOpen": {"enabled": True, "level": "warning"},
    "liftgateOpen": {"enabled": True, "level": "warning"},
    "sunroofOpen": {"enabled": True, "level": "warning"},
    "tyrePressure": {"enabled": True, "level": "critical"},
    "chargeComplete": {"enabled": True, "level": "info", "targetPct": None},
    "chargeInterrupted": {"enabled": True, "level": "warning", "targetPct": None, "minGapPct": 3},
    "chargingStarted": {"enabled": True, "level": "info"},
    "serviceDue": {"enabled": True, "level": "warning", "belowKm": 800},
    "notPluggedInHome": {
        "enabled": True, "level": "warning", "graceMin": 20,
        "afterHour": None, "beforeHour": None,
    },
    # thresholdKm 0.3048 = 1000 ft -- ordinary parked-GPS jitter (garages,
    # multipath) can drift tens of meters; this needs a real move, not noise.
    "unexpectedMove": {
        "enabled": True, "level": "critical", "thresholdKm": 0.3048, "sustainedMin": 3,
    },
    "cantGetHome": {
        "enabled": True, "level": "warning", "reservePct": 15, "roadFactor": 1.3,
        "roundTrip": False, "warnMarginPct": 25,
    },
}

DEFAULTS = {"title": "Kia EV9", "quietWhileDriving": True, "checks": {}}


def _num(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _tri(v):
    if v is True:
        return True
    if v is False:
        return False
    return None


def _any_open(s, prefix):
    vals = [s.get(prefix + c) for c in CORNERS]
    if any(v is True for v in vals):
        return True
    if all(v is False for v in vals):
        return False
    return None


def _open_list(s, prefix):
    return [c for c in CORNERS if s.get(prefix + c) is True]


def _check_cfg(cfg, name):
    d = CHECK_DEFAULTS.get(name, {"enabled": True, "level": "warning"})
    u = (cfg.get("checks") or {}).get(name)
    if u is False:
        return {"enabled": False}
    if u is True or u is None:
        return dict(d)
    return {**d, **u}


def _now_ms():
    return time.time() * 1000.0


def in_hour_window(hr, after, before):
    """afterHour..beforeHour (local, before exclusive); after > before wraps
    midnight (20 -> 7 = evenings and overnight). See conditions.js."""
    if after is None and before is None:
        return True
    if after is None:
        return hr < before
    if before is None:
        return hr >= after
    if after <= before:
        return after <= hr < before
    return hr >= after or hr < before


def _js_round(x):
    return math.floor(x + 0.5)


def _dist_text(km, units):
    return f"{_js_round(km)} km" if units == "metric" else f"{_js_round(km * 0.621371)} mi"


def evaluate(s, cfg, prev):
    s = s or {}
    cfg = {**DEFAULTS, **(cfg or {})}
    prev = prev or {}
    title = cfg.get("title") or DEFAULTS["title"]
    driving = cfg.get("quietWhileDriving") is not False and s.get("carOn") is True
    # see core/conditions.js's identical comment -- a pure gas vehicle has no
    # drive battery to read
    has_battery = s.get("powertrain") != "gas"
    # see core/conditions.js's identical comment -- a non-plug hybrid (HEV)
    # has no plug at all, same as gas
    can_plug_in = (
        s.get("canPlugIn") is not False if s.get("canPlugIn") is not None
        else s.get("powertrain") != "gas"
    )
    out = []

    def emit(reason, level, active, message, value=None, one_shot=False):
        out.append({
            "reason": reason,
            "level": level or "warning",
            "active": active,
            "oneShot": one_shot is True,
            "title": title,
            "message": message,
            "value": value or {},
        })

    # ---- battery thresholds (with hysteresis dead-band) ----
    def threshold(reason, cur, c, label):
        if not c.get("enabled"):
            return
        if cur is None:
            emit(reason, c.get("level"), None, f"{label} level unknown", {})
            return
        below = _num(c.get("belowPct"))
        clear = _num(c.get("clearPct")) if c.get("clearPct") is not None else below
        if below is None:
            active = None
        elif cur <= below:
            active = True
        elif cur >= clear:
            active = False
        else:
            active = prev.get(reason) is True
        emit(reason, c.get("level"), active, f"{label} low - {_js_round(cur)}%",
             {"pct": cur, "threshold": below})

    if has_battery:
        threshold("ev_battery_low", _num(s.get("batteryPct")), _check_cfg(cfg, "evBatteryLow"), "EV battery")
        threshold("ev_battery_critical", _num(s.get("batteryPct")), _check_cfg(cfg, "evBatteryCritical"), "EV battery critically")
    threshold("battery_12v_low", _num(s.get("car12vPct")), _check_cfg(cfg, "battery12vLow"), "12V battery")
    threshold("battery_12v_critical", _num(s.get("car12vPct")), _check_cfg(cfg, "battery12vCritical"), "12V battery critically")

    # ---- vehicle fault lamps (brake fluid, 12V system, ABS, airbag, ...) ----
    c_fault = _check_cfg(cfg, "vehicleFault")
    if c_fault.get("enabled"):
        faults = s.get("faults") if isinstance(s.get("faults"), list) else None
        f_active = None if faults is None else (len(faults) > 0)
        emit("vehicle_fault", c_fault.get("level"), f_active,
             ("Warning light: " + ", ".join(faults)) if f_active else "No fault lights",
             {"faults": faults or []})

    # ---- 12V draining while parked ----
    c_vd = _check_cfg(cfg, "battery12vDrain")
    if c_vd.get("enabled"):
        parked = s.get("carOn") is not True and s.get("charging") is not True and s.get("plugged") is not True
        over_ms = (_num(c_vd.get("overHours")) or 12) * 3600e3
        drop = _num(c_vd.get("dropPct")) or 8
        recent = sorted(
            [h for h in (s.get("history") or [])
             if h and _num(h.get("v12")) is not None and _now_ms() - h["t"] <= over_ms],
            key=lambda h: h["t"],
        )
        delta = (_num(recent[0]["v12"]) - _num(recent[-1]["v12"])) if len(recent) >= 2 else None
        if not parked or delta is None:
            vd_active = False if prev.get("battery_12v_drain") is True else None
        elif delta >= drop:
            vd_active = True
        elif delta <= drop / 2:
            vd_active = False
        else:
            vd_active = prev.get("battery_12v_drain") is True
        emit("battery_12v_drain", c_vd.get("level"), vd_active,
             (f"12V battery down {_js_round(delta)}% while parked" if delta is not None else "12V battery trend"),
             {"dropPct": _js_round(delta) if delta is not None else None,
              "overHours": _num(c_vd.get("overHours")) or 12})

    # ---- OTP / refresh-token expiry warning ----
    c_o = _check_cfg(cfg, "otpExpiring")
    if c_o.get("enabled"):
        age = _num(s.get("tokenAgeDays"))
        life = _num(c_o.get("lifetimeDays")) if _num(c_o.get("lifetimeDays")) is not None else (_num(s.get("otpLifetimeDays")) or 30)
        warn = _num(c_o.get("warnDays")) if _num(c_o.get("warnDays")) is not None else (_num(s.get("otpWarnDays")) or 7)
        if age is None:
            emit("otp_expiring", c_o.get("level"), None, "OTP age unknown")
        else:
            remaining = max(0, math.ceil(life - age))
            emit("otp_expiring", c_o.get("level"), (life - age) <= warn,
                 (f"OTP enrolment expires in ~{remaining} day" + ("" if remaining == 1 else "s"))
                 # lifetimeDays is a configured/assumed value (the actual
                 # refresh-token lifetime is controlled by Kia/Hyundai's own
                 # auth backend, which this app has no way to query) -- this
                 # is a heuristic estimate, not a confirmed expiry.
                 if remaining > 0 else
                 "OTP enrolment is well past its assumed lifetime - if sign-in starts failing, re-run enroll.py",
                 {"remainingDays": remaining, "ageDays": _js_round(age)})

    # ---- unlocked ----
    # (emits active=None while driving instead of being omitted entirely, so
    # a caller iterating `out` sees an explicit "not evaluated right now"
    # rather than the reason silently vanishing from the list)
    c_u = _check_cfg(cfg, "unlocked")
    if c_u.get("enabled"):
        locked = s.get("locked")
        emit("unlocked", c_u.get("level"),
             None if driving else _tri(True if locked is False else False if locked is True else None),
             "Vehicle is unlocked")

    # ---- open parts ----
    def open_bool(reason, c_key, message, raw):
        c = _check_cfg(cfg, c_key)
        if not c.get("enabled"):
            return
        emit(reason, c.get("level"), None if driving else _tri(raw), message)

    c_d = _check_cfg(cfg, "doorOpen")
    if c_d.get("enabled"):
        doors = _open_list(s, "door")
        emit("door_open", c_d.get("level"), None if driving else _any_open(s, "door"),
             (f"{CORNER[doors[0]]} door is open" if len(doors) == 1
              else f"{len(doors)} doors are open" if len(doors) > 1 else "Doors closed"),
             {"corners": doors})

    c_w = _check_cfg(cfg, "windowOpen")
    if c_w.get("enabled"):
        wins = _open_list(s, "win")
        emit("window_open", c_w.get("level"), None if driving else _any_open(s, "win"),
             (f"{CORNER[wins[0]]} window is open" if len(wins) == 1
              else f"{len(wins)} windows are open" if len(wins) > 1 else "Windows closed"),
             {"corners": wins})

    open_bool("hood_open", "hoodOpen", "Hood (frunk) is open", s.get("hood"))
    open_bool("liftgate_open", "liftgateOpen", "Liftgate is open", s.get("trunk"))
    open_bool("sunroof_open", "sunroofOpen", "Sunroof is open", s.get("sunroof"))

    # ---- tyre pressure ----
    c_t = _check_cfg(cfg, "tyrePressure")
    if c_t.get("enabled"):
        tyres = [c for c in CORNERS if s.get("tyre" + c) is True]
        if s.get("tyreAny") is True or tyres:
            t_active = True
        elif s.get("tyreAny") is False and all(s.get("tyre" + c) is not True for c in CORNERS):
            t_active = False
        else:
            t_active = None
        emit("tyre_pressure", c_t.get("level"), t_active,
             (("Low tyre pressure - " + ", ".join(CORNER[c] for c in tyres)) if tyres else "Tyre pressure warning")
             if t_active is True else "Tyre pressure OK",
             {"corners": tyres})

    # ---- charging complete / interrupted (one-shot events) ----
    was_charging = prev.get("_charging") is True
    stopped_now = was_charging and s.get("charging") is False
    soc = _num(s.get("batteryPct"))

    c_c = _check_cfg(cfg, "chargeComplete")
    if c_c.get("enabled"):
        target_c = _num(c_c.get("targetPct"))
        if target_c is None:
            target_c = _num(s.get("chargeLimitPct"))
        if target_c is None:
            target_c = 95
        complete = bool(stopped_now and soc is not None and soc >= target_c - 1)
        emit("charge_complete", c_c.get("level"), complete,
             "Charging complete" + (f" - {_js_round(soc)}%" if soc is not None else ""),
             {"pct": soc, "target": target_c}, True)

    c_i = _check_cfg(cfg, "chargeInterrupted")
    if c_i.get("enabled"):
        target_i = _num(c_i.get("targetPct"))
        if target_i is None:
            target_i = _num(s.get("chargeLimitPct"))
        if target_i is None:
            target_i = 95
        gap = _num(c_i.get("minGapPct")) if c_i.get("minGapPct") is not None else 3
        interrupted = bool(stopped_now and s.get("plugged") is True and soc is not None and soc < target_i - gap)
        emit("charge_interrupted", c_i.get("level"), interrupted,
             "Charging stopped early" + (f" - {_js_round(soc)}%" if soc is not None else ""),
             {"pct": soc, "target": target_i}, True)

    # ---- charging started (one-shot: reassurance it plugged in OK) ----
    c_cs = _check_cfg(cfg, "chargingStarted")
    if c_cs.get("enabled"):
        started_now = prev.get("_charging") is not True and s.get("charging") is True
        kw = _num(s.get("chargeKw"))
        emit("charging_started", c_cs.get("level"), bool(started_now),
             "Charging started" + (f" - {_js_round(kw * 10) / 10} kW" if kw else ""),
             {"kw": kw, "pct": soc}, True)

    # ---- next service due ----
    c_sv = _check_cfg(cfg, "serviceDue")
    if c_sv.get("enabled"):
        sv_km = _num(s.get("serviceKm"))
        below_km = _num(c_sv.get("belowKm")) if c_sv.get("belowKm") is not None else 800
        due_active = None if sv_km is None else sv_km <= below_km
        dist = (
            None if sv_km is None
            else f"{_js_round(sv_km)} km" if s.get("units") == "metric"
            else f"{_js_round(sv_km * 0.621371)} mi"
        )
        emit("service_due", c_sv.get("level"), due_active,
             "Service not due" if due_active is not True
             else "Service overdue" if sv_km <= 0
             else f"Service due - {dist} to go",
             {"km": sv_km, "remaining": dist})

    # ---- home but not plugged in ----
    c_hp = _check_cfg(cfg, "notPluggedInHome")
    if c_hp.get("enabled") and can_plug_in:
        grace = _num(c_hp.get("graceMin")) if c_hp.get("graceMin") is not None else 20
        home_min = _num(s.get("homeUnpluggedMin"))
        # `localHour` lets Home Assistant pass its own configured time zone
        # (the process TZ can differ, e.g. a container on UTC)
        local_hour = s.get("localHour")
        if not isinstance(local_hour, int):
            local_hour = time.localtime().tm_hour
        in_window = in_hour_window(local_hour,
                                   _num(c_hp.get("afterHour")), _num(c_hp.get("beforeHour")))
        if s.get("plugged") is True or s.get("atHome") is not True:
            hp_active = False
        elif home_min is not None and home_min >= grace and in_window:
            hp_active = True
        else:
            hp_active = prev.get("not_plugged_home") is True
        emit("not_plugged_home", c_hp.get("level"), None if driving else hp_active,
             "Home and not plugged in", {"minutesHome": home_min})

    # ---- moved while parked (tow / theft) ----
    c_mv = _check_cfg(cfg, "unexpectedMove")
    if c_mv.get("enabled"):
        mk = _num(s.get("movedWhileParkedKm"))
        mmin = _num(s.get("movedWhileParkedMin"))
        thr = _num(c_mv.get("thresholdKm")) if c_mv.get("thresholdKm") is not None else 0.3048
        sustained = _num(c_mv.get("sustainedMin")) if c_mv.get("sustainedMin") is not None else 3
        if mk is None:
            mv_active = None
        elif s.get("carOn") is True:
            mv_active = False
        elif mk >= thr and (mmin is None or mmin >= sustained):
            mv_active = True
        elif mk < thr / 2:
            mv_active = False
        else:
            mv_active = prev.get("unexpected_move") is True
        emit("unexpected_move", c_mv.get("level"), mv_active,
             (f"Vehicle moved {_js_round(mk) if mk >= 1 else _js_round(mk * 1000)}"
              f"{' km' if mk >= 1 else ' m'} while parked and off")
             if (mk is not None and mk >= thr) else "Parked position steady",
             {"movedKm": _js_round(mk * 100) / 100 if mk is not None else None})

    # ---- not enough range to get home ----
    c_gh = _check_cfg(cfg, "cantGetHome")
    if c_gh.get("enabled") and s.get("atHome") is True:
        # arrived home -- explicitly clear rather than just going silent, so a
        # caller relying on an active=False edge (not just the reason
        # vanishing from `out`) actually sees the alert clear and resets its
        # hysteresis.
        emit("cant_get_home", "warning", False, "Arrived home", {})
    elif c_gh.get("enabled") and s.get("atHome") is False:
        d_home = _num(s.get("homeDistanceKm"))
        rng = _num(s.get("rangeKm"))
        if d_home is not None and rng is not None and rng > 0:
            resv = _num(c_gh.get("reservePct")) if c_gh.get("reservePct") is not None else 15
            road = _num(c_gh.get("roadFactor")) or 1.3
            usable = rng * (1 - resv / 100)
            if c_gh.get("roundTrip") is True:
                usable = usable / 2
            need = d_home * road
            slack = usable - need
            warn_at = need * ((_num(c_gh.get("warnMarginPct")) or 25) / 100)
            if slack < 0:
                gh_active = True
            elif slack > warn_at:
                gh_active = False
            else:
                gh_active = prev.get("cant_get_home") is True
            emit("cant_get_home", "critical" if slack < 0 else "warning", gh_active,
                 (f"Not enough range to get home — need ~{_dist_text(need, s.get('units'))}, "
                  f"~{_dist_text(usable, s.get('units'))} usable")
                 if slack < 0 else
                 f"Range getting tight for the drive home — ~{_dist_text(slack, s.get('units'))} slack",
                 {"homeKm": _js_round(d_home), "usableKm": _js_round(usable), "needKm": _js_round(need)})

    # An unknown charging sample carries the last known state forward
    # instead of erasing it (see conditions.js).
    charging_now = _tri(s.get("charging"))
    if charging_now is None and prev.get("_charging") in (True, False):
        charging_now = prev.get("_charging")
    return {"conditions": out, "meta": {"charging": charging_now}}
