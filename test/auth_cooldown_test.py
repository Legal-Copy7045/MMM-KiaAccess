"""kia_client.connect()'s auth-failure circuit breaker.

Prompted by a real incident: a broken re-login inside hyundai_kia_connect_api
(AuthenticationError: "Re-login failed: 'int' object has no attribute 'get'")
kept getting retried on HA's normal setup-retry schedule, and the account
got locked out of Kia Connect entirely. Nothing before this distinguished
"the API had a blip, retry soon is fine" from "authentication is repeatedly
and identically failing" -- both just retried at the same cadence, which is
exactly what turns a broken login into a lockout.

Run: python test/auth_cooldown_test.py
"""
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# kia_client.connect() does `from hyundai_kia_connect_api import
# VehicleManager` etc. as LOCAL imports inside the function body -- stub the
# whole package in sys.modules before importing kia_client, same idea as
# ha_import_check.py's stand-in for the same package.
_fake_pkg = types.ModuleType("hyundai_kia_connect_api")


class _AuthenticationError(Exception):
    pass


class _AuthenticationOTPRequired(_AuthenticationError):
    pass  # a subclass in the real library too


class _FakeToken:
    @staticmethod
    def from_dict(raw):
        return raw


# "refresh": what update_vehicle_with_cached_state() does -- None (ok),
# "auth" (the library's _retry_on_auth_error wrapper's
# AuthenticationError("Re-login failed: ..."), raised AFTER connect()
# already succeeded), "otp", or "other" (a non-auth failure).
_CONTROL = {"fail": False, "calls": 0, "refresh": None, "refresh_calls": 0}


class _FakeVehicleManager:
    def __init__(self, **kw):
        self.token = None
        self._kw = kw

    def check_and_refresh_token(self):
        _CONTROL["calls"] += 1
        if _CONTROL["fail"] == "network":
            raise ConnectionError("simulated: DNS lookup failed")
        if _CONTROL["fail"] == "server-5xx":
            # library >= 5.5.4: an HTTP 5xx during the Europe CCI sign-in
            raise _ServiceTemporaryUnavailable("Signin failed: HTTP 503")
        if _CONTROL["fail"] == "api-reject":
            # how Hyundai/Genesis USA reject a bad password: a plain APIError
            raise _APIError("Login failed: Invalid credentials")
        if _CONTROL["fail"]:
            raise _AuthenticationError("Re-login failed: 'int' object has no attribute 'get'")

    @property
    def vehicles(self):
        return {"V1": type("V", (), {"id": "V1", "VIN": "V1"})()}

    def update_vehicle_with_cached_state(self, vehicle_id):
        _CONTROL["refresh_calls"] += 1
        mode = _CONTROL["refresh"]
        if mode == "auth":
            raise _AuthenticationError(
                "Re-login failed: 'int' object has no attribute 'get'"
            )
        if mode == "otp":
            raise _AuthenticationOTPRequired("OTP required to refresh token")
        if mode == "other":
            raise ValueError("simulated non-auth failure (timeout, bad payload)")


_fake_pkg.VehicleManager = _FakeVehicleManager
_token_mod = types.ModuleType("hyundai_kia_connect_api.Token")
_token_mod.Token = _FakeToken
_exceptions_mod = types.ModuleType("hyundai_kia_connect_api.exceptions")
_exceptions_mod.AuthenticationOTPRequired = _AuthenticationOTPRequired
_exceptions_mod.AuthenticationError = _AuthenticationError
_APIError = type("APIError", (Exception,), {})
_exceptions_mod.APIError = _APIError
_exceptions_mod.RateLimitingError = type("RateLimitingError", (_exceptions_mod.APIError,), {})
_ServiceTemporaryUnavailable = type("ServiceTemporaryUnavailable", (_APIError,), {})
_exceptions_mod.ServiceTemporaryUnavailable = _ServiceTemporaryUnavailable
sys.modules["hyundai_kia_connect_api"] = _fake_pkg
sys.modules["hyundai_kia_connect_api.Token"] = _token_mod
sys.modules["hyundai_kia_connect_api.exceptions"] = _exceptions_mod

import kia_client as K  # noqa: E402

JOB = {"region": "USA", "brand": "KIA", "username": "u@e.com", "password": "pw", "token": {}}


def _reset(tmpdir):
    _CONTROL["fail"] = False
    _CONTROL["calls"] = 0
    _CONTROL["refresh"] = None
    _CONTROL["refresh_calls"] = 0
    K._HERE = tmpdir  # redirect auth-state (and token) files into a scratch dir
    K.time.time = lambda: _NOW["t"]


_NOW = {"t": 1_000_000.0}


# ---- pure state-machine functions ----
s = {}
s = K._record_auth_failure(s, now=0)
assert s["consecutiveFailures"] == 1
s = K._record_auth_failure(s, now=10)
assert s["consecutiveFailures"] == 2
assert "cooldownUntil" not in s
s = K._record_auth_failure(s, now=20)
assert s["consecutiveFailures"] == 0, "the threshold-triggering failure resets the counter for the next window"
assert s.get("cooldownUntil") == 20 + K.AUTH_COOLDOWN_BASE_MIN * 60
assert K._cooldown_remaining_sec(s, now=20) > 0
assert K._cooldown_remaining_sec(s, now=s["cooldownUntil"] + 1) == 0

# a failure outside the window doesn't inherit the earlier count
s2 = {"consecutiveFailures": 2, "lastFailureAt": 0}
s2 = K._record_auth_failure(s2, now=K.AUTH_FAILURE_WINDOW_SEC + 100)
assert s2["consecutiveFailures"] == 1, "a failure long after the last one must not carry over the old streak"

# Home Assistant polls every 30 minutes, MagicMirror backs off to 40: a login that keeps failing is still paused
for gap in (30 * 60, 40 * 60):
    s2 = {}
    for n in range(3):
        s2 = K._record_auth_failure(s2, now=n * gap)
    assert s2.get("cooldownUntil"), f"3 failures {gap} s apart must pause sign-ins"

# repeated cooldowns escalate (capped)
s3 = {"cooldownsTriggered": 1}
s3 = K._record_auth_failure(s3, now=0)
s3 = K._record_auth_failure(s3, now=1)
s3 = K._record_auth_failure(s3, now=2)
assert s3["cooldownUntil"] == 2 + K.AUTH_COOLDOWN_BASE_MIN * 2 * 60, "second cooldown must be longer than the first"

s4 = {"cooldownsTriggered": 20}  # way past any real escalation
s4 = K._record_auth_failure(s4, now=0)
s4 = K._record_auth_failure(s4, now=1)
s4 = K._record_auth_failure(s4, now=2)
assert s4["cooldownUntil"] == 2 + K.AUTH_COOLDOWN_MAX_MIN * 60, "escalation must cap, not grow forever"

# ---- connect() end to end, through the real auth-state file ----
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)

    # a single failure must NOT trip the breaker -- connect() re-raises the
    # underlying exception as-is (not wrapped), and a normal retry schedule
    # is still fine below the threshold
    _CONTROL["fail"] = True
    for i in range(K.AUTH_FAILURE_THRESHOLD - 1):
        try:
            K.connect(JOB)
            raise AssertionError("connect() should have raised")
        except K.ClientError as e:
            raise AssertionError(f"must not wrap a sub-threshold failure as ClientError: {e}")
        except Exception as e:
            assert "cooling down" not in str(e).lower()
        _NOW["t"] += 5

    assert _CONTROL["calls"] == K.AUTH_FAILURE_THRESHOLD - 1, (
        "every sub-threshold attempt must actually call check_and_refresh_token()"
    )

    # the THRESHOLD-th consecutive failure trips the breaker
    try:
        K.connect(JOB)
        raise AssertionError("connect() should have raised")
    except K.ClientError as e:
        assert "cooling down" in str(e).lower()
    assert _CONTROL["calls"] == K.AUTH_FAILURE_THRESHOLD

    # while cooling down, connect() must refuse WITHOUT even attempting
    # check_and_refresh_token() again -- the whole point is zero further
    # traffic to Kia's servers during the window
    _NOW["t"] += 60  # still well inside the 30-min cooldown
    try:
        K.connect(JOB)
        raise AssertionError("connect() should have raised while cooling down")
    except K.ClientError as e:
        assert "cooling down" in str(e).lower()
    assert _CONTROL["calls"] == K.AUTH_FAILURE_THRESHOLD, (
        "a call during the cooldown window must not touch check_and_refresh_token() at all"
    )

    # once the cooldown expires, connect() tries again -- and it succeeds.
    # A successful connect() alone must NOT clear the failure history: it
    # only proves the LOCAL token was usable, not that the server will
    # accept the very next request (see the post-connect scenarios below).
    _NOW["t"] += K.AUTH_COOLDOWN_BASE_MIN * 60 + 1
    _CONTROL["fail"] = False
    vm, _ = K.connect(JOB)  # must succeed, no exception
    assert _CONTROL["calls"] == K.AUTH_FAILURE_THRESHOLD + 1

    state_file = K._auth_state_file(JOB)
    assert K._load_auth_state(state_file) != {}, (
        "connect() success alone must not wipe the failure history -- the "
        "server can still reject the first real API call"
    )
    # ...it clears only once a real API call has ALSO gone through
    K._refresh_cached_state(vm, JOB)
    assert K._load_auth_state(state_file) == {}, (
        "a successful state refresh must clear the auth-state file"
    )


# ---- the failure mode from the upstream issue (Hyundai-Kia-Connect/
# hyundai_kia_connect_api#1313): connect() succeeds (the local token is
# fine), then the library's own _retry_on_auth_error wrapper re-logs-in
# inside update_all_vehicles_with_cached_state() and that raises
# AuthenticationError("Re-login failed: ..."). That used to bypass the
# breaker entirely (only check_and_refresh_token() was guarded), and even a
# counted failure would have been wiped by the next poll's successful
# connect(). Every poll re-attempted the failing login on the normal
# schedule -- the pattern that got an account locked out. ----
def _poll_via_fetch():
    return K.fetch(dict(JOB, refresh=False))


with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["refresh"] = "auth"

    for i in range(K.AUTH_FAILURE_THRESHOLD - 1):
        try:
            _poll_via_fetch()
            raise AssertionError("fetch() should have raised")
        except K.ClientError as e:
            raise AssertionError(f"a sub-threshold failure must re-raise the original error: {e}")
        except _AuthenticationError as e:
            assert "Re-login failed" in str(e)
        _NOW["t"] += 5

    try:
        _poll_via_fetch()
        raise AssertionError("fetch() should have raised")
    except K.ClientError as e:
        assert "cooling down" in str(e).lower(), e
    assert _CONTROL["refresh_calls"] == K.AUTH_FAILURE_THRESHOLD

    # cooling down: the next poll must not touch Kia at all -- neither the
    # token check nor the API call
    calls_before, refresh_before = _CONTROL["calls"], _CONTROL["refresh_calls"]
    _NOW["t"] += 60
    try:
        _poll_via_fetch()
        raise AssertionError("fetch() should have refused during the cooldown")
    except K.ClientError as e:
        assert "cooling down" in str(e).lower()
    assert (_CONTROL["calls"], _CONTROL["refresh_calls"]) == (calls_before, refresh_before), (
        "no traffic of any kind may reach Kia while cooling down"
    )

# run_command() shares the same guarded refresh
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["refresh"] = "auth"
    for i in range(K.AUTH_FAILURE_THRESHOLD):
        try:
            K.run_command(dict(JOB, command="lock"))
            raise AssertionError("run_command() should have raised")
        except K.ClientError as e:
            assert i == K.AUTH_FAILURE_THRESHOLD - 1 and "cooling down" in str(e).lower(), (i, e)
        except _AuthenticationError:
            assert i < K.AUTH_FAILURE_THRESHOLD - 1
        _NOW["t"] += 5

# an OTP-required response is NOT a rejected login: it maps to OtpRequired
# (same as connect()) and is not counted toward the breaker
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["refresh"] = "otp"
    for i in range(K.AUTH_FAILURE_THRESHOLD + 1):
        try:
            _poll_via_fetch()
            raise AssertionError("fetch() should have raised")
        except K.OtpRequired:
            pass
    assert K._load_auth_state(K._auth_state_file(JOB)) == {}, "OTP-required must not count as an auth failure"

# a non-auth failure (timeout, bad payload, ...) propagates untouched and is
# not counted -- the breaker is for rejected logins, not every hiccup
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["refresh"] = "other"
    for i in range(K.AUTH_FAILURE_THRESHOLD + 1):
        try:
            _poll_via_fetch()
            raise AssertionError("fetch() should have raised")
        except ValueError:
            pass
    assert K._load_auth_state(K._auth_state_file(JOB)) == {}

# a cooldown that has already EXPIRED leaves a stale cooldownUntil in the
# state file. The first (sub-threshold) failure afterward must re-raise the
# raw error like any other sub-threshold failure -- not be mistaken for a
# fresh cooldown ("cooling down for ~-29 min").
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["fail"] = True
    for i in range(K.AUTH_FAILURE_THRESHOLD):
        try:
            K.connect(JOB)
        except Exception:
            pass
        _NOW["t"] += 5
    _NOW["t"] += K.AUTH_COOLDOWN_BASE_MIN * 60 + K.AUTH_FAILURE_WINDOW_SEC + 1  # cooldown over
    try:
        K.connect(JOB)
        raise AssertionError("connect() should have raised")
    except K.ClientError as e:
        raise AssertionError(f"first failure after an expired cooldown was mistaken for a new cooldown: {e}")
    except Exception as e:
        assert "cooling down" not in str(e).lower()

# ---- issue #2: a cooldown earned by one password / PIN / library version
# must not hold back a corrected one -- and a fingerprint-gate rejection
# (9035) says to update the library ----
def _trip(job):
    err = None
    for _ in range(K.AUTH_FAILURE_THRESHOLD):
        try:
            K.fetch(dict(job, refresh=False))
        except K.ClientError as e:
            err = e
        except _AuthenticationError:
            pass
        _NOW["t"] += 5
    return err


with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["refresh"] = "auth"
    assert "cooling down" in str(_trip(JOB)).lower()
    # same password: refused without contacting Kia
    calls = _CONTROL["calls"]
    try:
        K.fetch(dict(JOB, refresh=False))
        raise AssertionError("same password must still be cooling down")
    except K.ClientError as e:
        assert "cooling down" in str(e).lower()
    assert _CONTROL["calls"] == calls
    # corrected password: a new attempt goes straight through
    _CONTROL["refresh"] = None
    K.fetch(dict(JOB, password="the-right-one", refresh=False))
    assert _CONTROL["calls"] == calls + 1, "a changed password must not wait out the cooldown"
    # an updated library counts as a new attempt too
    _CONTROL["refresh"] = "auth"
    assert "cooling down" in str(_trip(JOB)).lower()
    K._LIBRARY_VERSION = "9.9.9"
    _CONTROL["refresh"] = None
    K.fetch(dict(JOB, refresh=False))
    K._LIBRARY_VERSION = None


with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _orig_update = _FakeVehicleManager.update_vehicle_with_cached_state

    def _gate(self, vehicle_id):
        raise _AuthenticationError(
            'CCI token exchange failed: HTTP 400 -- {"code":"9035","message":"Unusual activity"}'
        )

    _FakeVehicleManager.update_vehicle_with_cached_state = _gate
    try:
        msg = str(_trip(JOB))
    finally:
        _FakeVehicleManager.update_vehicle_with_cached_state = _orig_update
    assert "9035" in msg and "npm install" in msg and "HACS" in msg, msg

# ---- the attempt fingerprint on disk is a salted, slow hash (CodeQL
# py/weak-sensitive-data-hashing): no plain digest of the password, a
# per-file salt, owner-only file, and an old unsalted key is discarded ----
import hashlib  # noqa: E402
import json  # noqa: E402
import stat as _stat  # noqa: E402

with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["refresh"] = "auth"
    _trip(JOB)
    path = K._auth_state_file(JOB)
    with open(path, encoding="utf-8") as fh:
        saved = json.load(fh)
    raw = "|".join(["pw", "", K._library_version()])
    assert len(saved.get("attemptSalt", "")) == 32, saved
    assert saved["attemptKey"] == hashlib.pbkdf2_hmac(
        "sha256", raw.encode(), bytes.fromhex(saved["attemptSalt"]), K._ATTEMPT_KDF_ITERATIONS
    ).hex()
    assert hashlib.sha256(raw.encode()).hexdigest()[:16] not in json.dumps(saved), \
        "the old unsalted digest must not be stored"
    assert K._ATTEMPT_KDF_ITERATIONS >= 100_000
    if os.name == "posix":
        assert _stat.S_IMODE(os.stat(path).st_mode) == 0o600, oct(os.stat(path).st_mode)
    # a second, unrelated file gets its own salt
    other = dict(JOB, username="someone@else.com")
    _trip(other)
    with open(K._auth_state_file(other), encoding="utf-8") as fh:
        assert json.load(fh)["attemptSalt"] != saved["attemptSalt"]
    # a state file written by an older version (unsalted key) is reset
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"attemptKey": hashlib.sha256(raw.encode()).hexdigest()[:16],
                   "cooldownUntil": _NOW["t"] + 3600}, fh)
    assert K._state_for_attempt(path, JOB) == {}
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == {}

# ---- only a rejected login counts: a network outage (or timeout, rate limit,
# server error) during connect() is re-raised but never recorded, so it can't
# start or escalate the cooldown ----
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["fail"] = "network"
    for _ in range(K.AUTH_FAILURE_THRESHOLD + 2):
        try:
            K.connect(JOB)
            raise AssertionError("connect() should have raised")
        except ConnectionError:
            pass
        except K.ClientError as e:
            raise AssertionError(f"a network error must not trip the cooldown: {e}")
        _NOW["t"] += 5
    assert K._load_auth_state(K._auth_state_file(JOB)) == {}, "network errors must not be recorded"
    _CONTROL["fail"] = False

# ---- a Kia server error (HTTP 5xx) during sign-in is transient, not a
# rejected login: never recorded, never trips the cooldown ----
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["fail"] = "server-5xx"
    for _ in range(K.AUTH_FAILURE_THRESHOLD + 2):
        try:
            K.connect(JOB)
            raise AssertionError("connect() should have raised")
        except _ServiceTemporaryUnavailable:
            pass
        except K.ClientError as e:
            raise AssertionError(f"a server error must not trip the cooldown: {e}")
        _NOW["t"] += 5
    assert K._load_auth_state(K._auth_state_file(JOB)) == {}, "server errors must not be recorded"
    _CONTROL["fail"] = False

# ---- a login rejected with a plain APIError (Hyundai/Genesis USA, most Kia
# USA codes) still counts: the cooldown trips after the threshold ----
with tempfile.TemporaryDirectory() as tmpdir:
    _reset(tmpdir)
    _CONTROL["fail"] = "api-reject"
    seen = []
    for _ in range(K.AUTH_FAILURE_THRESHOLD + 1):
        try:
            K.connect(JOB)
        except K.ClientError as e:
            seen.append("cooldown" if "cooling down" in str(e).lower() else "other")
        except _APIError:
            seen.append("api")
        _NOW["t"] += 5
    assert "cooldown" in seen, f"an APIError login rejection must trip the cooldown: {seen}"
    _CONTROL["fail"] = False

# ---- the default 30-minute poll: failures that far apart still count as in a row ----
_state = {}
for _i in range(K.AUTH_FAILURE_THRESHOLD):
    _state = K._record_auth_failure(_state, now=1000 + _i * 1800)
assert _state.get("cooldownUntil"), "three failed 30-minute polls must start the pause"

# ---- Home Assistant keeps the state in its own folder, not next to kia_client.py ----
with tempfile.TemporaryDirectory() as tmpdir:
    try:
        K.set_state_dir(tmpdir)
        assert os.path.dirname(K._auth_state_file(JOB)) == tmpdir
        assert os.path.basename(K._auth_state_file(JOB)).startswith("kia_access.authstate-")
    finally:
        K.set_state_dir(None)

print("all auth_cooldown tests passed")
