"""kia_client.REGION_INT must agree with the installed library's own region
numbering -- an off-by-one here silently sends an account to another
country's API.

Run: python test/region_map_test.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import kia_client  # noqa: E402
from hyundai_kia_connect_api.const import REGIONS  # noqa: E402

expected = {
    "EU": "Europe", "CA": "Canada", "USA": "USA", "CN": "China",
    "AU": "Australia", "IN": "India", "NZ": "New Zealand", "BR": "Brazil",
    "EU-CCI": "Europe (CCI/GSPA)",
}
for code, lib_name in expected.items():
    num = kia_client.REGION_INT[code]
    assert REGIONS[num] == lib_name, f"{code} -> {num} is {REGIONS[num]!r}, want {lib_name!r}"
for alias, code in (("EUROPE", "EU"), ("INDIA", "IN"), ("BRAZIL", "BR"), ("US", "USA")):
    assert kia_client.REGION_INT[alias] == kia_client.REGION_INT[code], alias

spec = {"regions": ["EU", "EU-CCI", "AU", "NZ", "IN", "CN", "BR"]}
assert kia_client.command_allowed(spec, "EU-CCI") and kia_client.command_allowed(spec, "eu_cci")
assert kia_client.command_allowed(spec, "EU")
assert kia_client.command_allowed(spec, "europe"), "aliases count"
assert not kia_client.command_allowed(spec, "USA")
assert not kia_client.command_allowed(spec, "CA")
assert not kia_client.command_allowed(spec, "Mars")
assert kia_client.command_allowed({}, "USA"), "no regions list = everywhere"

# --- the vehicle profile read (library >= 5.6) -----------------------------
# initialize_vehicles() reads it for every car. A poll, the sign-in and the
# live-update connection must not (a new manager each time = extra requests
# every poll); a command reads it where the shared EU-style API uses it.
import tempfile  # noqa: E402

from hyundai_kia_connect_api import VehicleManager  # noqa: E402
from hyundai_kia_connect_api.Vehicle import Vehicle  # noqa: E402

_reads = []
_orig_check = VehicleManager.check_and_refresh_token


def _fake_check(vm):
    api = vm.api
    api.get_vehicles = lambda token: [Vehicle(id="car-1"), Vehicle(id="car-2")]
    if "update_vehicle_profile" not in vars(api):  # not switched off
        api.update_vehicle_profile = lambda token, vehicle: _reads.append(vehicle.id)
    vm.token = object()
    vm.initialize_vehicles()
    assert set(vm.vehicles) == {"car-1", "car-2"}


VehicleManager.check_and_refresh_token = _fake_check
try:
    with tempfile.TemporaryDirectory() as tmp:
        kia_client.set_state_dir(tmp)
        for region, brand, on_command in (
                ("EU", "KIA", True), ("AU", "KIA", True), ("NZ", "KIA", True),
                ("IN", "KIA", True), ("CN", "KIA", True), ("CA", "KIA", False),
                ("EU-CCI", "KIA", False), ("EU-CCI", "HYUNDAI", False)):
            job = {"region": region, "brand": brand, "username": "morgan@example.com",
                   "password": "x", "token": None}
            for kwargs, want in (({}, False), ({"read_profile": True}, on_command)):
                _reads.clear()
                kia_client.connect(job, **kwargs)
                assert _reads == (["car-1", "car-2"] if want else []), (region, brand, kwargs, _reads)
            _reads.clear()
            _fake_check(kia_client.make_manager(job))
            assert not _reads, ("sign-in", region, _reads)
finally:
    VehicleManager.check_and_refresh_token = _orig_check
    kia_client.set_state_dir(None)

# --- address lookup: no login email, and a failure doesn't fail the fetch ---
_vm = kia_client.make_manager({"region": "EU", "brand": "KIA", "username": "morgan@example.com",
                               "password": "x", "geocode": True})
assert _vm.geocode_api_enable is True and _vm.geocode_api_use_email is False


class _Api:
    def update_geocoded_location(self, **kw):
        raise ConnectionError("url: /reverse?lat=1&lon=2")


_vm.api = _Api()
kia_client._soft_geocoding(_vm)
_vm.api.update_geocoded_location(token=None, vehicle=None)

# --- error text never carries a query string or the login email -------------
_text = kia_client.error_text(ConnectionError(
    "HTTPSConnectionPool(host='x.example', port=443): Max retries exceeded with url: "
    "/reverse?lat=40.7123&lon=-111.7456&email=alex%40example.com (Caused by Y)"),
    {"username": "alex@example.com"})
assert "40.7123" not in _text and "alex" not in _text and "Caused by Y" in _text, _text
_text = kia_client.error_text(ConnectionError("url: /enrollment/details/Alex@example.com (Caused by Y)"),
                              {"username": "alex@example.com"})
assert "lex@" not in _text and "(account)" in _text, _text
assert kia_client.error_text(kia_client.ClientError("set a VIN")) == "set a VIN"
assert kia_client.jsonable(float("nan")) is None and kia_client.jsonable(1.5) == 1.5

# a list of the library's enums is shown by value, not "CLASS.MEMBER"
from hyundai_kia_connect_api.const import DRIVING_INSIGHT_FEATURE  # noqa: E402

assert kia_client._flatten_scalar_seq(list(DRIVING_INSIGHT_FEATURE)) == "TIRE_PRESSURE, TRIPS"
print("region map tests passed")
