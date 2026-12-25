"""custom_components/kia_access/account_poll.py -- the shared-login
AccountPoller and select_own_vehicle().

Prompted by a real multi-vehicle account: before this, an N-vehicle HA
account meant N independent config entries each logging in and polling
Kia's account-level API on their own schedule -- roughly N times the
account-level API traffic a single-vehicle account generates for the exact
same data, real exposure to the same rate-limiting/lockout risk the
auth-failure circuit breaker (see test/auth_cooldown_test.py) exists to
contain. AccountPoller shares one login/fetch across every coordinator for
the same account; select_own_vehicle() is how each coordinator then picks
its own vehicle back out of that shared, all-vehicles result.

Run: python test/account_poll_test.py
"""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# account_poll.py does `from . import kia_client` -- a relative import, so it
# must be imported as part of a package. Build a minimal fake package
# pointing straight at the real files on disk rather than requiring the
# full homeassistant install ha_import_check.py needs.
_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG_DIR = os.path.join(_HERE, "..", "custom_components", "kia_access")

_pkg = types.ModuleType("_kia_access_pkg_test")
_pkg.__path__ = [_PKG_DIR]
sys.modules["_kia_access_pkg_test"] = _pkg

import importlib  # noqa: E402

kia_client = importlib.import_module("_kia_access_pkg_test.kia_client")
sys.modules["_kia_access_pkg_test.kia_client"] = kia_client
account_poll = importlib.import_module("_kia_access_pkg_test.account_poll")

AccountPoller = account_poll.AccountPoller
select_own_vehicle = account_poll.select_own_vehicle


# --------------------------------------------------------------------------
# select_own_vehicle()
# --------------------------------------------------------------------------

def _v(vin):
    return {"VIN": vin}


# no VIN configured (single-vehicle account, the common case): the one
# vehicle returned is picked automatically
got = select_own_vehicle([_v("VIN1")], "")
assert got["VIN"] == "VIN1"

# no VIN configured, multiple vehicles: genuinely ambiguous -- must raise,
# not silently guess vehicle 0
try:
    select_own_vehicle([_v("VIN1"), _v("VIN2")], "")
    raise AssertionError("expected a ClientError for an unconfigured multi-vehicle account")
except kia_client.ClientError as err:
    assert "2 vehicles" in str(err) and "VIN" in str(err), str(err)

# no VIN configured, account returned 0 vehicles this poll
try:
    select_own_vehicle([], "")
    raise AssertionError("expected a ClientError for 0 vehicles")
except kia_client.ClientError as err:
    assert "no matching vehicles" in str(err)

# VIN configured and present (case/whitespace-insensitive): picked out
got = select_own_vehicle([_v("vin1"), _v("VIN2")], " Vin1 ")
assert got["VIN"] == "vin1"

# VIN configured but the account currently has other (different) vehicles --
# diagnostic message must name both the configured VIN and what was seen
try:
    select_own_vehicle([_v("VIN2"), _v("VIN3")], "VIN1")
    raise AssertionError("expected a ClientError for a VIN mismatch")
except kia_client.ClientError as err:
    msg = str(err)
    assert "VIN1" in msg and "VIN2" in msg and "VIN3" in msg, msg

# VIN configured, but this poll returned 0 vehicles at all -- distinct
# "transient gap" message, not "your VIN is wrong"
try:
    select_own_vehicle([], "VIN1")
    raise AssertionError("expected a ClientError for 0 vehicles with a configured VIN")
except kia_client.ClientError as err:
    assert "VIN1" in str(err) and "0 vehicles this poll" in str(err)

# VIN configured, account HAS vehicles this poll, but one has neither a VIN
# nor an id (a badly degraded API response) -- it must still show up in the
# "account currently has" list as an unidentified vehicle, not silently
# vanish and make the diagnostic undercount what was actually returned
try:
    select_own_vehicle([_v("VIN2"), {"VIN": None, "id": None}], "VIN1")
    raise AssertionError("expected a ClientError for a VIN mismatch")
except kia_client.ClientError as err:
    msg = str(err)
    assert "VIN2" in msg, msg
    assert "unidentified" in msg, (
        "a vehicle with neither VIN nor id must still be represented, not silently dropped: " + msg
    )
    assert "0 vehicles this poll" not in msg, (
        "the account DID return vehicles this poll -- must not claim otherwise " + msg
    )


# --------------------------------------------------------------------------
# AccountPoller: dedup window + refcount bookkeeping
# --------------------------------------------------------------------------

class _FakeHass:
    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


_calls = {"n": 0}
_payloads = []


def _fake_fetch(job):
    _calls["n"] += 1
    # the poller must always force allVehicles + a blank vin, regardless of
    # what the calling coordinator's own job dict asked for
    assert job["allVehicles"] is True
    assert job["vin"] == ""
    return {"ok": True, "vehicles": [_v("VIN1")], "meta": {"call": _calls["n"]}}


account_poll.kia_client.fetch = _fake_fetch

poller = AccountPoller(_FakeHass(), "acct-hash")
assert poller.refcount == 0

job = {"vin": "VIN1", "allVehicles": False, "username": "u"}

r1 = asyncio.run(poller.async_fetch(job))
assert _calls["n"] == 1 and r1["meta"]["call"] == 1

# a second call right away must reuse the cached payload, not fetch again
r2 = asyncio.run(poller.async_fetch(job))
assert _calls["n"] == 1, "a call inside the dedup window must not re-fetch"
assert r2 is r1, "a dedup-window hit must return the exact cached payload"

# force the dedup window to have elapsed -- the NEXT call must fetch fresh
poller._last_fetched_at -= account_poll.DEDUP_WINDOW_SEC + 1
r3 = asyncio.run(poller.async_fetch(job))
assert _calls["n"] == 2 and r3["meta"]["call"] == 2, (
    "a call outside the dedup window must trigger a real fetch"
)

# an explicit live-wakeup request (a manual "Refresh now", or "poll car
# directly" on) must ALWAYS do a real fetch, even inside the dedup window --
# an adversarial-review finding: the dedup cache used to be blind to job
# content entirely, so a user's explicit "Refresh now" landing within
# DEDUP_WINDOW_SEC of a sibling coordinator's ordinary (cache-only) poll
# would silently hand back that few-seconds-stale cached payload instead of
# actually waking the car -- exactly what the user asked NOT to happen.
assert (asyncio.run(poller.async_fetch(job)))["meta"]["call"] == 2, (
    "sanity: still inside the dedup window for the ordinary case"
)
assert _calls["n"] == 2
live_job = {"vin": "VIN1", "allVehicles": False, "username": "u",
            "refresh": True, "forceRefreshTimeout": 45}
r_live = asyncio.run(poller.async_fetch(live_job))
assert _calls["n"] == 3 and r_live["meta"]["call"] == 3, (
    "a live-wakeup request must bypass the dedup cache and do a real fetch, "
    f"even inside the window -- got {_calls['n']} calls"
)
# its result is still cached for whoever calls next (an ordinary poll right
# after a manual refresh shouldn't ALSO trigger its own real fetch)
r_after_live = asyncio.run(poller.async_fetch(job))
assert _calls["n"] == 3 and r_after_live is r_live, (
    "a forced fetch's result must still populate the cache for later ordinary callers"
)
# refresh: True but forceRefreshTimeout: 0 is NOT a live-wakeup request
# (matches kia_client.fetch()'s own "timeout > 0" gate) -- must still hit
# the cache
no_timeout_job = {"vin": "VIN1", "allVehicles": False, "username": "u",
                   "refresh": True, "forceRefreshTimeout": 0}
r_no_timeout = asyncio.run(poller.async_fetch(no_timeout_job))
assert _calls["n"] == 3 and r_no_timeout is r_live, (
    "refresh=True with forceRefreshTimeout=0 must still be treated as cache-only"
)

# a FAILED fetch must also be deduped within the same window -- a sibling
# coordinator's call while the account is broken must reuse that failure
# instead of independently retrying the same broken login, which is what
# actually accelerates tripping kia_client.py's own auth-failure cooldown
_fail_calls = {"n": 0}


def _fake_fetch_fails(job):
    _fail_calls["n"] += 1
    raise kia_client.ClientError(f"simulated auth failure #{_fail_calls['n']}")


account_poll.kia_client.fetch = _fake_fetch_fails
fail_poller = AccountPoller(_FakeHass(), "acct-hash-2")

try:
    asyncio.run(fail_poller.async_fetch(job))
    raise AssertionError("expected the simulated failure to propagate")
except kia_client.ClientError as err:
    assert "simulated auth failure #1" in str(err)
assert _fail_calls["n"] == 1

# a second call right away must re-raise the SAME cached failure, not
# attempt its own independent (also-failing) fetch
try:
    asyncio.run(fail_poller.async_fetch(job))
    raise AssertionError("expected the cached failure to be re-raised")
except kia_client.ClientError as err:
    assert "simulated auth failure #1" in str(err), (
        f"must re-raise the CACHED failure, not a fresh one: {err}"
    )
assert _fail_calls["n"] == 1, "a call inside the dedup window must not retry a failing fetch"

# outside the window, a fresh attempt is made (and can itself fail again,
# or succeed if whatever was broken has since cleared)
fail_poller._last_error_at -= account_poll.DEDUP_WINDOW_SEC + 1
try:
    asyncio.run(fail_poller.async_fetch(job))
    raise AssertionError("expected a fresh failure outside the dedup window")
except kia_client.ClientError as err:
    assert "simulated auth failure #2" in str(err)
assert _fail_calls["n"] == 2

# and a SUCCESS after a cached failure must clear that cached failure, not
# leave it lingering to wrongly short-circuit some later call
account_poll.kia_client.fetch = _fake_fetch
fail_poller._last_error_at -= account_poll.DEDUP_WINDOW_SEC + 1
ok_result = asyncio.run(fail_poller.async_fetch(job))
assert ok_result["ok"] is True
assert fail_poller._last_error is None, "a success must clear any previously cached failure"

# a failed LIVE wake (forced) is that car's own: a sibling's cache read right
# after it does its own fetch instead of inheriting the wake error
account_poll.kia_client.fetch = _fake_fetch_fails
wake_poller = AccountPoller(_FakeHass(), "acct-hash-wake")
_fail_calls["n"] = 0
try:
    asyncio.run(wake_poller.async_fetch(dict(job, refresh=True, forceRefreshTimeout=45)))
    raise AssertionError("expected the forced fetch to fail")
except kia_client.ClientError:
    pass
account_poll.kia_client.fetch = _fake_fetch
assert asyncio.run(wake_poller.async_fetch(dict(job, refresh=False)))["ok"] is True

# refcount is plain bookkeeping the caller (see __init__.py's
# async_setup_entry/async_unload_entry) owns -- exercise the same pattern
# here so a regression in either side shows up
poller.refcount += 1
poller.refcount += 1
assert poller.refcount == 2, "two coordinators sharing this account's poller"
poller.refcount -= 1
assert poller.refcount == 1, "unloading one entry must not drop the other's reference"
poller.refcount -= 1
assert poller.refcount == 0, "unloading the last entry must leave nothing referencing it"

# a live wake asks kia_client to wake only this coordinator's own car,
# even though every car on the account is read back
_seen = []
account_poll.kia_client.fetch = lambda j: (_seen.append(dict(j)), _fake_fetch(j))[1]
wake_poller = account_poll.AccountPoller(_FakeHass(), "acct-wake-own")
asyncio.run(wake_poller.async_fetch({**job, "vin": "CARB", "refresh": True, "forceRefreshTimeout": 30}))
assert _seen[-1]["wakeVin"] == "CARB" and _seen[-1]["allVehicles"] is True and _seen[-1]["vin"] == ""
wake_poller._last_fetched_at -= account_poll.DEDUP_WINDOW_SEC + 1
asyncio.run(wake_poller.async_fetch({**job, "vin": "CARB", "refresh": False}))
assert _seen[-1]["wakeVin"] == "", "a cache read wakes nobody"
account_poll.kia_client.fetch = _fake_fetch

# a car whose own refresh failed (kia_client meta.vehicleErrors) fails
# just its coordinator, with the real reason
try:
    select_own_vehicle([_v("VIN1")], "VIN2", {"VIN2": "APIError: 5031"})
    raise AssertionError("expected the per-vehicle error")
except kia_client.ClientError as err:
    assert "5031" in str(err), err
assert select_own_vehicle([_v("VIN1")], "VIN1", {"VIN2": "APIError: 5031"})["VIN"] == "VIN1", (
    "a sibling's failure doesn't touch this car"
)

# full check BUG-002: the dedup window starts when a fetch ENDS -- a sibling
# that waited on the lock through a slow live wake still reuses its result
_slow_now = {"t": 1_000_000.0}
_real_time = account_poll.time.time
account_poll.time.time = lambda: _slow_now["t"]
try:
    slow_calls = {"n": 0}

    def _slow_fetch(job):
        slow_calls["n"] += 1
        _slow_now["t"] += 45  # a 45 s live wake-up
        return {"ok": True, "vehicles": [_v("VIN1")], "meta": {}}

    account_poll.kia_client.fetch = _slow_fetch
    slow_poller = AccountPoller(_FakeHass(), "acct-slow")
    asyncio.run(slow_poller.async_fetch(dict(job, refresh=True, timeout=45)))
    _slow_now["t"] += 1
    asyncio.run(slow_poller.async_fetch(job))
    assert slow_calls["n"] == 1, "a sibling right after a slow fetch must reuse it"
finally:
    account_poll.time.time = _real_time
    account_poll.kia_client.fetch = _fake_fetch

print("account_poll_test: ok")
