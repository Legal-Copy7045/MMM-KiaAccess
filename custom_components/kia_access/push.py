"""Live (push) updates for Europe (CCI) cars, one connection per account.

The library keeps an MQTT connection open and calls back when a car reports
new status. Each callback makes that car's coordinator read Kia's
server cache, which the car has just updated -- never a wake-up, whatever
"poll the car directly" says -- at most once per PUSH_REFRESH_MIN_SEC; a push
inside that window is held until it ends, not dropped. The window counts
from the last fetch or push-triggered read, whether it worked or not, so a
failing account isn't asked again every few seconds. Owned by the
account's AccountPoller (see account_poll.py).
"""
from __future__ import annotations

import asyncio
import logging
import time

from . import kia_client
from .const import DEFAULT_ENABLE_PUSH, DOMAIN, PUSH_REFRESH_MIN_SEC

_LOGGER = logging.getLogger(__name__)


def push_wanted(entry) -> bool:
    return bool(entry.options.get("enable_push", DEFAULT_ENABLE_PUSH))


class AccountPush:
    def __init__(self, hass, poller) -> None:
        self.hass = hass
        self.poller = poller
        self._vm = None
        self._lock = asyncio.Lock()
        self._held = None  # the timer for a push held by the throttle
        self._stopped = False
        self._last_read = 0.0  # when a push last triggered a cache read
        self._pushed: set[str] = set()  # the cars whose push hasn't been read yet

    def _in_use(self) -> bool:
        # the poller is dropped once its last entry unloads (or fails setup)
        return getattr(self.poller, "refcount", 1) > 0

    @property
    def running(self) -> bool:
        return self._vm is not None

    @property
    def connected(self) -> bool:
        return kia_client.push_connected(self._vm)

    def _coordinators(self) -> list:
        return [c for c in (self.hass.data.get(DOMAIN) or {}).values()
                if getattr(c, "account_poller", None) is self.poller]

    async def async_ensure_started(self, job: dict) -> None:
        """Start push once, after a successful fetch of an entry that wants
        it (the caller checks push_wanted). A failure is logged and retried
        at the next fetch; it never affects polling."""
        if self._vm is not None or not kia_client.push_supported(job):
            return
        async with self._lock:
            if self._vm is not None or not self._in_use():
                return
            self._stopped = False
            try:
                vm = await self.hass.async_add_executor_job(
                    kia_client.start_push, job, self._on_status, self._on_connection)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("live updates could not start: %s", exc)
                return
            if vm is None:
                return
            if self._stopped or not self._in_use():  # stopped while starting
                await self.hass.async_add_executor_job(kia_client.stop_push, vm)
                return
            self._vm = vm
            _LOGGER.debug("live updates started")
            self._update_entities()

    def set_token(self, token) -> None:
        kia_client.set_push_token(self._vm, token)

    async def async_stop_if_unwanted(self) -> None:
        """After an entry unloads or changes its options: close the connection
        when no car left on the account has live updates on."""
        if self._vm is not None and not any(push_wanted(c.entry) for c in self._coordinators()):
            await self.async_stop()

    async def async_stop(self) -> None:
        self._stopped = True
        if self._held is not None:
            self._held()
            self._held = None
        self._pushed.clear()
        vm, self._vm = self._vm, None
        if vm is not None:
            await self.hass.async_add_executor_job(kia_client.stop_push, vm)
            self._update_entities()

    # --- library callbacks: these run on the library's own thread ---------
    def _on_status(self, vehicle_id, topic) -> None:
        self._call_on_loop(lambda: self._push_received(vehicle_id))

    def _on_connection(self, connected) -> None:
        self._call_on_loop(self._update_entities)

    def _call_on_loop(self, func) -> None:
        # the event loop may already be closed (Home Assistant shutting down):
        # never let that raise inside the library's own thread
        try:
            self.hass.loop.call_soon_threadsafe(func)
        except RuntimeError:
            pass

    # --- on the event loop --------------------------------------------------
    def _push_received(self, vehicle_id=None) -> None:
        if self._vm is None:
            return
        self._pushed.add(str(vehicle_id or ""))
        if self._held is not None:
            return
        last = max(self.poller.last_fetched_at, self._last_read)
        wait = PUSH_REFRESH_MIN_SEC - (time.time() - last)
        if wait > 0:
            from homeassistant.helpers.event import async_call_later
            self._held = async_call_later(self.hass, wait, self._release_held)
            return
        self._refresh_from_cache()

    def _release_held(self, _now=None) -> None:
        self._held = None
        if self._vm is not None:
            self._refresh_from_cache()

    def _refresh_from_cache(self) -> None:
        self._last_read = time.time()
        pushed, self._pushed = self._pushed, set()
        wanting = [c for c in self._coordinators() if push_wanted(c.entry)]
        # Only the cars that pushed: a refresh restarts a coordinator's timer,
        # so one busy car would keep putting off a parked one's own update
        # (its wake-up included). A push for a car we can't place reads all.
        ids = {str((getattr(c, "vehicle", None) or {}).get("id") or "") for c in wanting}
        everyone = not pushed or "" in pushed or not pushed <= ids
        for coordinator in wanting:
            own = str((getattr(coordinator, "vehicle", None) or {}).get("id") or "")
            if not everyone and own not in pushed:
                continue
            # the one-shot "read the cache" flag: this refresh never wakes the car
            coordinator._retry_from_cache = True  # noqa: SLF001
            self.hass.async_create_task(coordinator.async_request_refresh())

    def _update_entities(self) -> None:
        for coordinator in self._coordinators():
            coordinator.async_update_listeners()
