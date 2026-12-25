"""kia_client.fetch(): which cars a live wake-up reaches, and VINs in messages.

  - a single-car job (vin set, no wakeVin) wakes only that car, not every car on the account;
  - MagicMirror's rotate mode (allVehicles + wakeVins) wakes only the listed cars;
  - Home Assistant's wakeVin still wins; no vin, wakeVin or wakeVins wakes every car (unchanged);
  - the no-match error and the empty-state warning show only the last 4 characters of each VIN.

Run: python test/fetch_wake_test.py   (made-up VINs; nothing contacts Kia)
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import kia_client as K  # noqa: E402

VINS = ["KNDTEST0000000001", "KNDTEST0000000002", "KNDTEST0000000003"]


class _VM:
    def __init__(self):
        self.vehicles = {v: types.SimpleNamespace(id=v, VIN=v, name=v[-4:]) for v in VINS}
        self.woken = []

    def force_refresh_vehicle_state(self, vid):
        self.woken.append(vid)


def _run(job):
    vm = _VM()
    K.connect = lambda job, token_file=None: (vm, None)
    K._refresh_cached_state = lambda vm, job: {}
    K.dump_vehicle = lambda v, region=None: {"VIN": v.VIN, "last_updated_at": "2026-11-30T10:00:00Z", "data": {"x": 1}}
    K.token_dict = lambda vm, enrolled_at: None
    base = {"region": "USA", "brand": "KIA", "username": "u@example.invalid", "password": "pw",
            "refresh": True, "forceRefreshTimeout": 5}
    out = K.fetch(dict(base, **job))
    return vm.woken, out


woken, _ = _run({"vin": VINS[0]})
assert woken == [VINS[0]], f"a single-car job must wake only its own car, woke {woken}"

woken, _ = _run({"vin": "", "allVehicles": True, "wakeVins": [VINS[0], VINS[2]]})
assert sorted(woken) == [VINS[0], VINS[2]], f"rotate mode wakes only the listed cars, woke {woken}"

woken, _ = _run({"vin": "", "allVehicles": True, "wakeVins": []})
assert woken == [], f"a rotate list with no VINs wakes no car, woke {woken}"

woken, _ = _run({"vin": "", "allVehicles": True, "wakeVin": VINS[1]})
assert woken == [VINS[1]], f"Home Assistant's wakeVin wakes only that car, woke {woken}"

woken, _ = _run({"vin": "", "allVehicles": True})
assert sorted(woken) == VINS, "with nothing to narrow it, every car is woken (unchanged)"

# VINs in messages: last 4 characters only
assert K.mask_vin(VINS[0]) == "…0001"
msg = str(K._no_match_error(_VM(), "KNDOTHER000000099"))
assert all(v not in msg for v in VINS + ["KNDOTHER000000099"]), msg
assert "…0001" in msg and "…0099" in msg, msg

K.dump_vehicle = lambda v, region=None: {"VIN": v.VIN, "last_updated_at": None, "data": {}}
vm = _VM()
K.connect = lambda job, token_file=None: (vm, None)
out = K.fetch({"region": "USA", "brand": "KIA", "username": "u", "password": "p", "vin": "",
               "allVehicles": True, "refresh": False})
warning = out["meta"]["warning"]
assert all(v not in warning for v in VINS) and "…0002" in warning, warning

print("all fetch_wake tests passed")
