"""Live (push) updates for Europe (CCI) cars: kia_client's start_push /
set_push_token / stop_push, and custom_components/kia_access/push.py's
AccountPush (one connection per account, cache-only refresh, throttle).

Run: python test/push_test.py
"""
import asyncio
import datetime as _dt
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import hyundai_kia_connect_api  # noqa: E402
from hyundai_kia_connect_api.Token import Token  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG_DIR = os.path.join(_HERE, "..", "custom_components", "kia_access")
_pkg = types.ModuleType("_kia_access_pkg_push")
_pkg.__path__ = [_PKG_DIR]
sys.modules["_kia_access_pkg_push"] = _pkg

import importlib  # noqa: E402

kia_client = importlib.import_module("_kia_access_pkg_push.kia_client")
kia_client.set_state_dir(tempfile.mkdtemp())

_TOKEN = Token(username="driver@example.com", password="pw", access_token="A1",
               refresh_token="R1", valid_until=_dt.datetime(2099, 1, 1, tzinfo=_dt.timezone.utc)
               ).to_dict()


def _job(region="EU-CCI", token=_TOKEN):
    job = {"username": "driver@example.com", "password": "pw", "pin": "", "region": region,
           "brand": "KIA"}
    if token is not None:
        job["token"] = token
    return job


# --- push_supported: Europe CCI only --------------------------------------
assert kia_client.push_supported({"region": "EU-CCI"})
for region in ("EU", "USA", "CA", "AU"):
    assert not kia_client.push_supported({"region": region}), region


# --- start_push with a fake VehicleManager --------------------------------
class _FakeApi:
    def update_vehicle_profile(self, token, vehicle):
        raise AssertionError("the push connection must not read vehicle profiles")


class _FakeVM:
    instances = []
    start_result = True
    raise_not_implemented = False

    def __init__(self, **kw):
        self.kw = kw
        self.token = kw.get("token")
        self.vehicles = {}
        self.api = _FakeApi()
        self.started = []
        self.stopped = False
        self.refreshed = False
        self.status_cb = self.conn_cb = None
        _FakeVM.instances.append(self)

    def check_and_refresh_token(self):  # replaced on the instance by start_push
        self.refreshed = True
        return True

    def set_push_status_callback(self, cb):
        self.status_cb = cb

    def set_push_connection_change_callback(self, cb):
        self.conn_cb = cb

    def initialize_vehicles(self):
        self.vehicles = {"car-1": object(), "car-2": object()}

    def start_push(self, vehicle_id):
        if _FakeVM.raise_not_implemented:
            raise NotImplementedError
        self.started.append(vehicle_id)
        return _FakeVM.start_result

    def stop_push(self):
        self.stopped = True

    @property
    def is_push_connected(self):
        return bool(self.started) and not self.stopped


_real_vm = hyundai_kia_connect_api.VehicleManager
hyundai_kia_connect_api.VehicleManager = _FakeVM
try:
    def on_status(vehicle_id, topic):
        pass

    # a failure after the first car started closes what was opened, then raises
    _orig_start = _FakeVM.start_push

    def _second_fails(self, vehicle_id):
        if vehicle_id == "car-2":
            raise RuntimeError("broker refused")
        return _orig_start(self, vehicle_id)

    _FakeVM.start_push = _second_fails
    try:
        kia_client.start_push(_job(), on_status)
        raise AssertionError("expected the start failure to propagate")
    except RuntimeError:
        pass
    assert _FakeVM.instances[-1].started == ["car-1"] and _FakeVM.instances[-1].stopped
    _FakeVM.start_push = _orig_start
    _FakeVM.instances.clear()

    # not CCI, or no saved token: nothing is opened
    assert kia_client.start_push(_job(region="EU"), on_status) is None
    assert kia_client.start_push(_job(token=None), on_status) is None
    assert not _FakeVM.instances

    vm = kia_client.start_push(_job(), on_status)
    assert isinstance(vm, _FakeVM) and vm.started == ["car-1", "car-2"]
    assert vm.status_cb is on_status
    assert vm.token.access_token == "A1"
    # one token lineage: the library's reconnect loop can't refresh or log in
    assert vm.check_and_refresh_token() is False and not vm.refreshed
    # nor does it read every car's profile (library >= 5.6)
    assert vm.api.update_vehicle_profile(None, None) is None
    assert kia_client.push_connected(vm)

    # each fetch hands its token over
    newer = dict(_TOKEN, access_token="A2")
    kia_client.set_push_token(vm, newer)
    assert vm.token.access_token == "A2"
    kia_client.set_push_token(vm, None)  # a fetch without a token changes nothing
    assert vm.token.access_token == "A2"

    kia_client.stop_push(vm)
    assert vm.stopped and vm.status_cb is None and not kia_client.push_connected(vm)
    kia_client.stop_push(None)  # harmless

    # the account refuses push for every car: closed again, None returned
    _FakeVM.start_result = False
    vm = kia_client.start_push(_job(), on_status)
    assert vm is None and _FakeVM.instances[-1].stopped
    _FakeVM.start_result = True
    _FakeVM.raise_not_implemented = True
    assert kia_client.start_push(_job(), on_status) is None
    _FakeVM.raise_not_implemented = False

    # sign-in paused after repeated failures: push doesn't even try
    _orig = kia_client._cooldown_remaining_sec
    kia_client._cooldown_remaining_sec = lambda *a, **k: 300
    n = len(_FakeVM.instances)
    assert kia_client.start_push(_job(), on_status) is None and len(_FakeVM.instances) == n
    kia_client._cooldown_remaining_sec = _orig
finally:
    hyundai_kia_connect_api.VehicleManager = _real_vm


# --- AccountPush ----------------------------------------------------------
# push.py imports homeassistant.helpers.event only when it holds a push;
# stub it so this test runs without Home Assistant installed.
_later = []
_ev = types.ModuleType("homeassistant.helpers.event")


def _call_later(hass, delay, cb):
    _later.append((delay, cb))
    return lambda: _later.remove((delay, cb)) if (delay, cb) in _later else None


_ev.async_call_later = _call_later
for name in ("homeassistant", "homeassistant.helpers"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["homeassistant.helpers.event"] = _ev

push = importlib.import_module("_kia_access_pkg_push.push")


class _Loop:
    def call_soon_threadsafe(self, fn, *a):
        fn(*a)


class _Hass:
    def __init__(self):
        self.loop = _Loop()
        self.data = {}
        self.tasks = []

    def async_create_task(self, coro):
        self.tasks.append(coro)
        coro.close()

    async def async_add_executor_job(self, fn, *a):
        return fn(*a)


class _Entry:
    def __init__(self, options=None):
        self.options = options or {}


class _Coord:
    def __init__(self, poller):
        self.account_poller = poller
        self.entry = _Entry()
        self._retry_from_cache = False
        self.refreshes = 0
        self.listener_updates = 0

    async def async_request_refresh(self):
        self.refreshes += 1

    def async_update_listeners(self):
        self.listener_updates += 1


class _Poller:
    last_fetched_at = 0.0


assert push.push_wanted(_Entry()) is True  # on by default
assert push.push_wanted(_Entry({"enable_push": False})) is False

hass = _Hass()
poller = _Poller()
other = _Poller()
mine, sibling, elsewhere = _Coord(poller), _Coord(poller), _Coord(other)
hass.data["kia_access"] = {"a": mine, "b": sibling, "c": elsewhere}
ap = push.AccountPush(hass, poller)

opened = []


def _fake_start(job, on_status, on_connection):
    opened.append(job)
    vm = _FakeVM()
    vm.started = ["car-1"]
    vm.status_cb, vm.conn_cb = on_status, on_connection
    return vm


kia_client.start_push = _fake_start  # push.py reads it through the module
stopped = []
_real_stop = kia_client.stop_push
kia_client.stop_push = lambda vm: stopped.append(vm)


async def _main():
    # another region: never opened
    await ap.async_ensure_started(_job(region="EU"))
    assert not opened and not ap.running
    # opened once, however many coordinators ask
    await ap.async_ensure_started(_job())
    await ap.async_ensure_started(_job())
    assert len(opened) == 1 and ap.running and ap.connected
    vm = ap._vm
    assert mine.listener_updates == 1 and elsewhere.listener_updates == 0

    # a push long after the last fetch: every coordinator for THIS account
    # reads the cache now (never a wake-up); other accounts are untouched
    import time as _t
    poller.last_fetched_at = _t.time() - 600
    vm.status_cb("car-1", "CarStatus")
    assert mine.refreshes == 0  # scheduled as a task, not awaited inline
    assert len(hass.tasks) == 2 and mine._retry_from_cache and sibling._retry_from_cache
    assert not elsewhere._retry_from_cache and not _later

    # a push right after a fetch is held, not dropped, then released once
    hass.tasks.clear()
    mine._retry_from_cache = sibling._retry_from_cache = False
    poller.last_fetched_at = _t.time() - 10
    ap._last_read = 0.0  # as if the last push-triggered read was long ago
    vm.status_cb("car-1", "CarStatus")
    vm.status_cb("car-2", "CarStatus")  # a burst collapses into the one held push
    assert len(_later) == 1 and 45 < _later[0][0] <= 50 and not hass.tasks
    _later[0][1](None)
    assert len(hass.tasks) == 2 and mine._retry_from_cache
    _later.clear()

    # while fetches fail, last_fetched_at stays old: the last push-triggered
    # read still holds the next push back (no Kia call every few seconds)
    hass.tasks.clear()
    poller.last_fetched_at = _t.time() - 600
    vm.status_cb("car-1", "CarStatus")
    assert len(_later) == 1 and _later[0][0] > 55 and not hass.tasks
    _later[0][1](None)
    _later.clear()

    # connection changes update the entities (the "Live updates connected" sensor)
    before = mine.listener_updates
    vm.conn_cb(False)
    assert mine.listener_updates == before + 1

    # the fetch's token reaches the push connection
    ap.set_token(dict(_TOKEN, access_token="A9"))
    assert vm.token.access_token == "A9"

    # stopping drops a held push and closes the connection
    poller.last_fetched_at = _t.time()
    vm.status_cb("car-1", "CarStatus")
    assert len(_later) == 1
    await ap.async_stop()
    assert not _later and stopped == [vm] and not ap.running and not ap.connected
    hass.tasks.clear()
    vm.status_cb("car-1", "CarStatus")  # a late callback after stop does nothing
    assert not hass.tasks and not _later
    await ap.async_stop()  # twice is harmless
    assert stopped == [vm]

    # reopened by the next fetch
    await ap.async_ensure_started(_job())
    assert len(opened) == 2 and ap.running

    # once the poller's last entry is gone (unloaded or failed setup), a
    # start that was already queued doesn't open a connection
    await ap.async_stop()
    poller.refcount = 0
    await ap.async_ensure_started(_job())
    assert len(opened) == 2 and not ap.running


asyncio.run(_main())


async def _two_cars():
    """A push refreshes the car it's about, not its siblings (that would keep restarting their timers)."""
    h, p = _Hass(), _Poller()
    a, b = _Coord(p), _Coord(p)
    a.vehicle, b.vehicle = {"id": "car-1"}, {"id": "car-2"}
    h.data["kia_access"] = {"a": a, "b": b}
    q = push.AccountPush(h, p)
    await q.async_ensure_started(_job())
    q._vm.status_cb("car-1", "CarStatus")
    assert a._retry_from_cache and not b._retry_from_cache and len(h.tasks) == 1
    # held: both cars that pushed meanwhile are read
    a._retry_from_cache = False
    q._vm.status_cb("car-2", "CarStatus")
    q._vm.status_cb("car-1", "CarStatus")
    _later.pop()[1](None)
    assert a._retry_from_cache and b._retry_from_cache
    # an unknown car: everyone
    a._retry_from_cache = b._retry_from_cache = False
    q._last_read = 0.0
    q._vm.status_cb("car-9", "CarStatus")
    assert a._retry_from_cache and b._retry_from_cache
    # a car on the account that isn't in Home Assistant: nobody
    a._retry_from_cache = b._retry_from_cache = False
    q._last_read = 0.0
    q._vm.vehicles = {"car-1": 1, "car-2": 1, "car-3": 1}
    q._vm.status_cb("car-3", "CarStatus")
    assert not a._retry_from_cache and not b._retry_from_cache
    # live updates off for one car: it's left alone, the connection stays
    a._retry_from_cache = b._retry_from_cache = False
    a.entry.options = {"enable_push": False}
    q._last_read = 0.0
    q._vm.status_cb("car-9", "CarStatus")
    assert b._retry_from_cache and not a._retry_from_cache

asyncio.run(_two_cars())
kia_client.stop_push = _real_stop
print("push tests passed")
