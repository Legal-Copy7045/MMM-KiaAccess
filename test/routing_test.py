"""routing.py <-> core/routing.js parity check. Run: python test/routing_test.py"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import routing as R  # noqa: E402

origin = {"lat": 40.7539, "lon": -111.8103}
targets = [{"lat": 40.4406, "lon": -111.9959}, {"lat": 39.87, "lon": -111.49}]

# matrix_request: geoapify
g = R.matrix_request("geoapify", origin, targets, "KEY")
assert g["method"] == "POST"
assert "routematrix?apiKey=KEY" in g["url"]
gb = json.loads(g["body"])
assert gb["sources"][0]["location"] == [-111.8103, 40.7539]
assert len(gb["targets"]) == 2
assert gb["mode"] == "drive"

# matrix_request: tomtom
t = R.matrix_request("tomtom", origin, targets, "KEY2", {"traffic": False})
assert "matrix/2?key=KEY2" in t["url"]
tb = json.loads(t["body"])
assert tb["origins"][0]["point"]["latitude"] == 40.7539
assert tb["options"]["traffic"] == "historical"
assert tb["options"]["travelMode"] == "car"

# guards
assert R.matrix_request("geoapify", origin, targets, "") is None
assert R.matrix_request("geoapify", origin, [], "KEY") is None
assert R.matrix_request("nope", origin, targets, "KEY") is None
assert R.matrix_request("geoapify", {"lat": None, "lon": 1}, targets, "KEY") is None

g2 = R.matrix_request("geoapify", origin, [targets[0], {"lat": None, "lon": 2}], "KEY")
assert len(json.loads(g2["body"])["targets"]) == 1

# _ok() must reject an out-of-range-but-finite coordinate, not just None --
# these would otherwise be forwarded straight into a request sent to an
# external routing provider
assert R.matrix_request("geoapify", {"lat": 500, "lon": 1}, targets, "KEY") is None, (
    "out-of-range origin latitude"
)
assert R.matrix_request("geoapify", {"lat": 1, "lon": 500}, targets, "KEY") is None, (
    "out-of-range origin longitude"
)
g3 = R.matrix_request(
    "geoapify", origin, [targets[0], {"lat": 500, "lon": 2}], "KEY"
)
assert len(json.loads(g3["body"])["targets"]) == 1, (
    "an out-of-range target must be filtered out, not just an all-None one"
)

# parse_matrix: geoapify
g_resp = {
    "sources_to_targets": [[
        {"source_index": 0, "target_index": 0, "distance": 42000, "time": 2400},
        {"source_index": 0, "target_index": 1, "distance": None, "time": None},
    ]]
}
gp = R.parse_matrix("geoapify", g_resp, 2)
assert gp[0]["durationMin"] == 40
assert abs(gp[0]["distanceKm"] - 42) < 0.001
assert gp[1] is None

# parse_matrix: tomtom
t_resp = {
    "data": [
        {"originIndex": 0, "destinationIndex": 0,
         "routeSummary": {"lengthInMeters": 42000, "travelTimeInSeconds": 2400}},
        {"originIndex": 0, "destinationIndex": 1,
         "routeSummary": {"lengthInMeters": 95000, "travelTimeInSeconds": 5400}},
    ]
}
tp = R.parse_matrix("tomtom", t_resp, 2)
assert tp[0]["durationMin"] == 40
assert tp[1]["durationMin"] == 90
assert abs(tp[1]["distanceKm"] - 95) < 0.001

# junk / empty
assert R.parse_matrix("geoapify", None, 2) == [None, None]
assert R.parse_matrix("tomtom", {}, 1) == [None]
assert R.parse_matrix("nope", t_resp, 2) == [None, None]

# geocode_request / parse_geocode -- global, not region-restricted at the
# request level (a caller judges plausibility by distance after the fact,
# via coordinator.py's _plausible_destination(); a previous version
# hardcoded countrycode:us/countrySet=US, silently failing to resolve any
# non-US address)
gg = R.geocode_request("geoapify", "100 Main St, Hillcrest", "K")
assert gg["method"] == "GET"
assert "geocode/search?text=100%20Main" in gg["url"]
assert "apiKey=K" in gg["url"]
assert "countrycode" not in gg["url"], "must not be region-restricted"
tg = R.geocode_request("tomtom", "100 Main St", "K2")
assert "/geocode/100%20Main%20St.json" in tg["url"] and "key=K2" in tg["url"]
assert "countrySet" not in tg["url"], "must not be region-restricted"
assert R.geocode_request("geoapify", "", "K") is None
assert R.geocode_request("nope", "x", "K") is None

gg_resp = {"features": [{"properties": {"lat": 40.71, "lon": -111.75, "formatted": "Hillcrest, PA"}}]}
assert R.parse_geocode("geoapify", gg_resp) == {"lat": 40.71, "lon": -111.75, "name": "Hillcrest, PA"}
tg_resp = {"results": [{"position": {"lat": 40.71, "lon": -111.75},
                        "address": {"freeformAddress": "Hillcrest, PA"}}]}
assert R.parse_geocode("tomtom", tg_resp) == {"lat": 40.71, "lon": -111.75, "name": "Hillcrest, PA"}
assert R.parse_geocode("geoapify", {"features": []}) is None
assert R.parse_geocode("tomtom", None) is None

# route_request / parse_route
rr = R.route_request("tomtom", origin, targets[0], "K")
assert rr["method"] == "GET"
assert "/calculateRoute/40.7539,-111.8103:40.4406,-111.9959/json" in rr["url"]
assert "computeTravelTimeFor=all" in rr["url"] and "traffic=true" in rr["url"]
assert R.route_request("tomtom", origin, {"lat": None, "lon": 1}, "K") is None
assert R.route_request("nope", origin, targets[0], "K") is None
gr = R.route_request("geoapify", origin, targets[0], "K")
assert "routing?waypoints=40.7539,-111.8103|40.4406,-111.9959" in gr["url"]

tt_route = {
    "routes": [{
        "summary": {
            "lengthInMeters": 34000, "travelTimeInSeconds": 2040,
            "noTrafficTravelTimeInSeconds": 1800, "trafficDelayInSeconds": 240,
        },
        "guidance": {"instructions": [
            {"routeOffsetInMeters": 0, "roadNumbers": ["PA 28"], "street": ""},
            {"routeOffsetInMeters": 22000, "roadNumbers": [], "street": "Greensburg Rd"},
            {"routeOffsetInMeters": 33900, "roadNumbers": [], "street": "Elm Street Dr"},
            {"routeOffsetInMeters": 34000},
        ]},
    }]
}
pr = R.parse_route("tomtom", tt_route)
assert pr["durationMin"] == 34
assert pr["typicalMin"] == 30
assert pr["delayMin"] == 4
assert abs(pr["distanceKm"] - 34) < 0.001
assert pr["via"] == "PA 28 · Greensburg Rd", pr["via"]

assert R.parse_route("tomtom", {"routes": []}) is None
assert R.parse_route("geoapify", None) is None
gp_route = {"features": [{"properties": {"time": 600, "distance": 8000,
    "legs": [{"steps": [{"name": "Main St", "distance": 5000},
                        {"name": "", "distance": 100}]}]}}]}
gpr = R.parse_route("geoapify", gp_route)
assert gpr["durationMin"] == 10
assert gpr["typicalMin"] is None
assert gpr["via"] == "Main St"

# is_valid_point mirrors matrix_request()'s own filter
assert R.is_valid_point({"lat": 40.0, "lon": -75.0})
assert not R.is_valid_point({"lat": 500, "lon": 0})
assert not R.is_valid_point({"lat": None, "lon": 0})
_req = R.matrix_request("geoapify", {"lat": 40, "lon": -75},
                        [{"lat": 41, "lon": -75}, {"lat": 500, "lon": 0}, {"lat": 42, "lon": -75}], "k")
import json as _j  # noqa: E402
assert len(_j.loads(_req["body"])["targets"]) == 2, "the invalid target is dropped"

# API keys are URL-encoded, as core/routing.js does (a stray & or space can't add parameters)
_enc = R.matrix_request("geoapify", origin, targets, "a&b c")
assert _enc["url"].endswith("apiKey=a%26b%20c"), _enc["url"]
_enc = R.geocode_request("tomtom", "Lakeview", "k#1")
assert "key=k%231" in _enc["url"], _enc["url"]

print("all routing tests passed")
