"""The library's log lines (message and traceback) and error text hold no position, id, token or login.

Run: python test/library_logs_test.py
"""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import hyundai_kia_connect_api.KiaUvoApiIN as india  # noqa: E402

import kia_client as k  # noqa: E402


def test_library_logs_and_errors_hold_nothing_private():
    k._filter_library_logs()
    seen = []

    class _Keep(logging.Handler):
        def emit(self, record):
            seen.append(self.format(record))

    log = india._LOGGER
    keep, level = _Keep(), log.level
    log.addHandler(keep)
    log.setLevel(logging.DEBUG)
    try:
        log.error("_get_location response: %s", {"resMsg": {"coord": {"lat": 12.3456, "lon": -98.7654}, "vin": "X1"}})
        log.error("Getting maintenance alert from https://x.invalid/spa/vehicles/0a1b2c3d-made-up/setting/alert")
        log.error({"accessToken": "tok-1", "controlToken": "tok-1", "Set-Cookie": "tok-1", "resCode": "0000"})
        log.error("refresh_token=tok-1&grant=x")
        try:
            raise RuntimeError("no reply from /spa/vehicles/9f8e7d6c-made-up/location?u=casey%40example.invalid")
        except RuntimeError:
            log.exception("location failed")
        log.debug("Got session id SESSION-1")
        log.debug('Sign In Response {"email":"morgan@example.invalid","code":9035}')
    finally:
        log.removeHandler(keep)
        log.setLevel(level)
    text = "\n".join(seen)
    for private in ("12.3456", "98.7654", "X1", "0a1b2c3d", "tok-1", "SESSION-1", "morgan", "casey", "9f8e7d6c"):
        assert private not in text, text
    assert "RuntimeError" in text and "0000" in text and "9035" in text, "what's needed to find a fault stays: " + text
    err = k.error_text(RuntimeError("Max retries exceeded with url: /enrollment/details/morgan%40example.invalid (timed out)"),
                        {"username": "morgan@example.invalid"})
    assert "morgan" not in err and "timed out" in err, err
    print("-- library logs and error text hold no position, id, token or login")


test_library_logs_and_errors_hold_nothing_private()
print("library log tests passed")
