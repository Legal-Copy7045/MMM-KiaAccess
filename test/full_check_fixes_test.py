"""Fixes from the 2026-12-14 full check (release 2.127.0):

- a service call naming an entry_id that isn't loaded is refused instead of
  running on the only loaded car (BUG-001);
- the quick-retry flag is set only when the retry was actually scheduled
  (BUG-006);
- diagnostics redact the car's nickname, vehicle id and registration date
  (BUG-008);
- the not-plugged-at-home hour window follows HA's time zone (BUG-004).

Run: pip install homeassistant && python test/full_check_fixes_test.py
"""
import logging
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.modules.setdefault("hyundai_kia_connect_api", type(sys)("hyundai_kia_connect_api"))

from homeassistant.exceptions import HomeAssistantError  # noqa: E402

import custom_components.kia_access as kia_access  # noqa: E402
from custom_components.kia_access import coordinator as coord_mod  # noqa: E402
from custom_components.kia_access import diagnostics  # noqa: E402
from custom_components.kia_access import conditions  # noqa: E402
from custom_components.kia_access.const import DOMAIN  # noqa: E402


def _coordinator():
    return coord_mod.KiaAccessCoordinator.__new__(coord_mod.KiaAccessCoordinator)


def test_unknown_entry_id_is_refused():
    car_a = _coordinator()
    hass = types.SimpleNamespace(data={DOMAIN: {"entry-a": car_a}})
    call = types.SimpleNamespace(data={"entry_id": "entry-b"})
    try:
        kia_access._coordinator_for(hass, call)
        raise AssertionError("a named entry that isn't loaded must not fall back to another car")
    except HomeAssistantError:
        pass
    assert kia_access._coordinator_for(hass, types.SimpleNamespace(data={"entry_id": "entry-a"})) is car_a
    assert kia_access._coordinator_for(hass, types.SimpleNamespace(data={})) is car_a
    print("-- an unloaded entry_id is refused; no entry_id still uses the only car")


def test_retry_flag_only_with_a_scheduled_retry():
    c = _coordinator()
    c._quick_retry_used = False
    c._retry_from_cache = False
    real = coord_mod.UpdateFailed

    class _OldUpdateFailed(Exception):
        def __init__(self, msg):  # HA before retry_after: no such keyword
            super().__init__(msg)

    coord_mod.UpdateFailed = _OldUpdateFailed
    try:
        err = c._update_failed("boom")
    finally:
        coord_mod.UpdateFailed = real
    assert isinstance(err, _OldUpdateFailed)
    assert c._retry_from_cache is False, "no quick retry -> the next poll may still wake the car"
    c._quick_retry_used = False
    c._update_failed("boom")
    assert c._retry_from_cache is True
    print("-- the cache-only retry flag follows a real quick retry")


def test_diagnostics_redact_vehicle_identity():
    for key in ("id", "name", "nickname", "registration_date", "VIN"):
        assert key in diagnostics._REDACT, key
    print("-- diagnostics redact the nickname, vehicle id and registration date")


def test_diagnostics_show_only_listed_options():
    out = diagnostics._options({
        "scan_interval": 30, "calendar_entities": ["calendar.morgan_example"], "home_charge_zone": "zone.home",
        "charge_rates": "Lake house=0.2", "a_new_option": "private until listed", "zone_entities": []})
    assert out == {"scan_interval": 30, "calendar_entities": "**REDACTED**", "home_charge_zone": "**REDACTED**",
                   "charge_rates": "**REDACTED**", "a_new_option": "**REDACTED**", "zone_entities": []}, out
    print("-- diagnostics show an option's value only when it's known to be harmless")


def test_library_logs_and_errors_hold_nothing_private():
    from custom_components.kia_access import kia_client as k
    import hyundai_kia_connect_api  # noqa: F401
    import hyundai_kia_connect_api.KiaUvoApiIN as india
    k._filter_library_logs()
    seen = []

    class _Keep(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    log = india._LOGGER
    keep, level = _Keep(), log.level
    log.addHandler(keep)
    log.setLevel(logging.DEBUG)
    try:
        log.error("_get_location response: %s", {"resMsg": {"coord": {"lat": 12.3456, "lon": -98.7654}, "vin": "X1"}})
        log.error("Getting maintenance alert from https://x.invalid/spa/vehicles/0a1b2c3d-made-up/setting/alert")
        log.error({"accessToken": "tok-1", "resCode": "0000"})
        log.debug("Got session id SESSION-1")
        log.debug('Sign In Response {"email":"morgan@example.invalid","code":9035}')
    finally:
        log.removeHandler(keep)
        log.setLevel(level)
    text = "\n".join(seen)
    for private in ("12.3456", "98.7654", "X1", "0a1b2c3d", "tok-1", "SESSION-1", "morgan"):
        assert private not in text, text
    assert "0000" in text and "9035" in text, "what's needed to find a fault stays: " + text
    err = k.error_text(RuntimeError("Max retries exceeded with url: /enrollment/details/morgan%40example.invalid (timed out)"),
                        {"username": "morgan@example.invalid"})
    assert "morgan" not in err and "timed out" in err, err
    print("-- library logs and error text hold no position, id, token or login")


def test_home_window_uses_given_local_hour():
    cfg = {"checks": {"notPluggedInHome": {"enabled": True, "graceMin": 0, "afterHour": 20, "beforeHour": 7}}}
    state = {"atHome": True, "plugged": False, "homeUnpluggedMin": 30, "canPlugIn": True}

    def active(hour):
        res = conditions.evaluate({**state, "localHour": hour}, cfg, {})
        items = res.get("conditions") if isinstance(res, dict) else None
        found = [c for c in (items or []) if c.get("reason") == "not_plugged_home"]
        return found[0].get("active") if found else None

    assert active(22) is True, active(22)
    assert active(12) is False, active(12)
    print("-- the at-home window follows the hour Home Assistant passes")


if __name__ == "__main__":
    test_unknown_entry_id_is_refused()
    test_retry_flag_only_with_a_scheduled_retry()
    test_diagnostics_redact_vehicle_identity()
    test_diagnostics_show_only_listed_options()
    test_library_logs_and_errors_hold_nothing_private()
    test_home_window_uses_given_local_hour()
    print("all full check fix tests passed")
