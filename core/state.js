/* Canonical vehicle-state builder for MMM-KiaAccess / the HA card.
 *
 * buildState(flat, opts) turns a flat map of `vehicle.*` values (as produced by
 * flatten.js over the bridge payload) into the normalised object consumed by
 * visuals.carDiagram() and conditions.evaluate(). Pure — no `this`, no DOM — so
 * MagicMirror, the Home Assistant Lovelace card, and the contract tests all run
 * the identical logic.
 *
 *   flat  : { "vehicle.ev_battery_percentage": 63, "_meta.tokenEnrolledAt": "...", ... }
 *   opts  : { history: [{t,ev,v12}], otpLifetimeDays: 30, otpWarnDays: 7 }
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.KiaAccessState = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  function buildState(flat, opts) {
    var f = flat || {};
    opts = opts || {};

    var bool = function (k) {
      var v = f["vehicle." + k];
      if (v === true || v === "true" || v === 1 || v === "1") return true;
      if (v === false || v === "false" || v === 0 || v === "0") return false;
      // some binary_sensor-shaped fields aren't strict 0/1 -- e.g. the EV9's
      // ev_battery_is_plugged_in comes back as a connector-type code (seen: 4
      // while actively charging), not a boolean. Any other finite number: 0
      // is false, anything else is true. Strings that aren't "true"/"false"
      // stay unknown (null) rather than guessing.
      if (typeof v === "number" && isFinite(v)) return v !== 0;
      return null;
    };
    var num = function (k) {
      var raw = f["vehicle." + k];
      if (raw == null || raw === "") return null; // Number(null) is 0 — guard it
      var v = Number(raw);
      return isFinite(v) ? v : null;
    };
    var anyTrue = function () {
      var vals = [].slice.call(arguments).map(bool);
      if (vals.some(function (v) { return v === true; })) return true;
      if (vals.every(function (v) { return v === false; })) return false;
      return null;
    };

    var hs = f["vehicle.headlamp_status"];
    var headlights = anyTrue(
      "headlamp_left_low",
      "headlamp_right_low",
      "headlamp_left_high",
      "headlamp_right_high",
      "headlamp_left_bifunc",
      "headlamp_right_bifunc"
    );
    if (headlights == null && typeof hs === "string") {
      var t = hs.trim().toLowerCase();
      // allow-list, not a deny-list: an unrecognized string ("unknown",
      // "unavailable", "error", "not_available", ...) must stay unknown
      // (null), not silently read as "on".
      if (["on", "low", "high", "bifunc", "1", "true"].indexOf(t) !== -1) headlights = true;
      else if (["off", "none", "0", "false"].indexOf(t) !== -1) headlights = false;
      else headlights = null;
    }

    var airTempC = num("air_temperature");       // climate set-point
    var outsideTempC = num("outside_temperature");
    var climate = (function () {
      if (bool("air_control_is_on") !== true) return null;
      if (airTempC != null && outsideTempC != null) {
        if (airTempC - outsideTempC >= 1) return "heat";
        if (outsideTempC - airTempC >= 1) return "cool";
      }
      return "on";
    })();

    var chargeLimitPct = (function () {
      var ac = num("ev_charge_limits_ac");
      var dc = num("ev_charge_limits_dc");
      var vals = [ac, dc].filter(function (v) { return v != null && v > 0; });
      return vals.length ? Math.max.apply(Math, vals) : null;
    })();

    var tokenAgeDays = (function () {
      var ts = f["_meta.tokenEnrolledAt"];
      if (!ts) return null;
      var ms = Date.now() - new Date(ts).getTime();
      return isFinite(ms) && ms >= 0 ? ms / 864e5 : null;
    })();

    // genuine fault lamps the car reports (only those that exist AND are on).
    // washer fluid / key-fob battery are deliberately not here — not "critical".
    var FAULTS = [
      ["brake_oil_warning_is_on", "Brake fluid low"],
      ["brake_fluid_warning_is_on", "Brake fluid low"],
      ["breaking_oil_warning_is_on", "Brake fluid low"],
      ["battery_auxiliary_fail_warning_is_on", "12V battery system fault"],
      ["air_bag_warning_is_on", "Airbag warning"],
      ["srs_warning_is_on", "Airbag (SRS) warning"],
      ["abs_warning_is_on", "ABS fault"],
      ["esc_warning_is_on", "Stability control fault"],
      ["engine_oil_warning_is_on", "Engine oil warning"],
      ["break_pad_warning_is_on", "Brake pad wear"],
      ["brake_pad_warning_is_on", "Brake pad wear"]
    ];
    var faults = [];
    var faultSeen = {};
    FAULTS.forEach(function (row) {
      if (bool(row[0]) === true && !faultSeen[row[1]]) {
        faultSeen[row[1]] = true;
        faults.push(row[1]);
      }
    });

    // vehicle.engine_type -> carDiagram()'s powertrain option
    // ("ev"|"gas"|"hybrid"). An unset/unrecognised value defaults to "ev",
    // matching this module's original EV-only diagram -- a genuinely
    // missing engine_type must never silently hide a real drive battery
    // reading behind a wrong guess.
    var engineTypeRaw = String(f["vehicle.engine_type"] || "").toUpperCase();
    var powertrain = (function () {
      if (engineTypeRaw === "ICE") return "gas";
      if (engineTypeRaw === "PHEV" || engineTypeRaw === "HEV") return "hybrid";
      return "ev";
    })();
    // "hybrid" (powertrain, above) covers BOTH plug-in hybrids (PHEV) and
    // conventional hybrids (HEV, e.g. a Kia Sportage Hybrid or Hyundai
    // Tucson Hybrid, both real models Kia/Hyundai sell alongside their PHEV
    // versions of the SAME car) -- an HEV has no plug at all, same as a gas
    // car, so anything that means "can this vehicle be plugged in" (the
    // notPluggedInHome alert, charging buttons/charge-limit sliders) needs
    // this finer distinction than powertrain alone provides. Unset/
    // unrecognised defaults to true, same fail-safe reasoning as powertrain
    // above -- a missing reading must never silently hide a real EV/PHEV's
    // plug-related alert or controls.
    var canPlugIn = engineTypeRaw !== "ICE" && engineTypeRaw !== "HEV";

    // ev_driving_range is EV-only -- an ICE/PHEV-on-gas vehicle never sets
    // it, and total_driving_range (Kia's "however you'd currently drive"
    // figure) is what every other range-reading call site in this project
    // already falls back to (coordinator.py, node_helper.js, the Lovelace
    // card, the range-map card) -- buildState()'s own rangeKm had fallen
    // behind those and stayed EV-only, silently going null for anything
    // that isn't a pure EV even though a usable range value exists.
    var rangeKm = num("ev_driving_range");
    if (rangeKm == null || rangeKm <= 0) rangeKm = num("total_driving_range");

    var gpsLat = num("location_latitude"), gpsLon = num("location_longitude");
    var gpsOk = gpsLat != null && gpsLon != null && Math.abs(gpsLat) <= 90 &&
      Math.abs(gpsLon) <= 180 && !(gpsLat === 0 && gpsLon === 0);
    return {
      batteryPct: num("ev_battery_percentage"),
      rangeKm: rangeKm,
      chargeKw: num("ev_charging_power"),
      chargeAmps: num("ev_charging_current"),
      charging: bool("ev_battery_is_charging"),
      plugged: bool("ev_battery_is_plugged_in"),
      v2l: bool("ev_v2l_status"),
      v2x: bool("ev_v2x_status"),
      locked: bool("is_locked"),
      carOn: anyTrue("engine_is_running", "accessory_on", "ign3", "remote_ignition"),
      headlights: headlights,
      doorFL: bool("front_left_door_is_open"),
      doorFR: bool("front_right_door_is_open"),
      doorRL: bool("back_left_door_is_open"),
      doorRR: bool("back_right_door_is_open"),
      winFL: bool("front_left_window_is_open"),
      winFR: bool("front_right_window_is_open"),
      winRL: bool("back_left_window_is_open"),
      winRR: bool("back_right_window_is_open"),
      hood: bool("hood_is_open"),
      trunk: bool("trunk_is_open"),
      sunroof: bool("sunroof_is_open"),
      defrost: bool("defrost_is_on"),
      rearHeat: bool("back_window_heater_is_on"),
      mirrorHeat: bool("side_mirror_heater_is_on"),
      steerHeat: bool("steering_wheel_heater_is_on"),
      climate: climate,
      airTempC: airTempC,
      outsideTempC: outsideTempC,
      tyreAny: bool("tire_pressure_all_warning_is_on"),
      tyreFL: bool("tire_pressure_front_left_warning_is_on"),
      tyreFR: bool("tire_pressure_front_right_warning_is_on"),
      tyreRL: bool("tire_pressure_rear_left_warning_is_on"),
      tyreRR: bool("tire_pressure_rear_right_warning_is_on"),
      // extra fields used by conditions.js (not drawn)
      car12vPct: num("car_battery_percentage"),
      chargeLimitPct: chargeLimitPct,
      capacityKwh: num("ev_battery_capacity"),
      serviceKm: num("next_service_distance"), // distance to the next service
      odometerKm: num("odometer"),
      // A (0,0) or out-of-range position is a missing GPS fix, not a place.
      locationLat: gpsOk ? gpsLat : null,
      locationLon: gpsOk ? gpsLon : null,
      faults: faults, // [] = no fault lamps; names of any that are on
      powertrain: powertrain, // "ev" | "gas" | "hybrid" -- for carDiagram()'s o.powertrain
      canPlugIn: canPlugIn, // false for gas AND non-plug hybrid (HEV) -- see comment above
      fuelPct: num("fuel_level"),
      history: opts.history || [],
      units: opts.units || "imperial", // "imperial" | "metric" — for messages
      tokenAgeDays: tokenAgeDays,
      otpLifetimeDays: opts.otpLifetimeDays,
      otpWarnDays: opts.otpWarnDays
    };
  }

  // Both Lovelace card sources (kia-access-card.src.js and
  // kia-range-map-card.src.js) turn a hass entity's `attributes` object
  // into the same `{ "vehicle.<key>": value }` shape buildState() expects
  // -- each one used to carry its own identical copy of this function
  // (byte-for-byte, including the same exclusion list) since they're
  // bundled as two separate IIFEs with no shared scope of their own; this
  // is the one place both already reach into (self.KiaAccessState, same as
  // buildState above) for exactly that kind of sharing.
  function flatFromAttributes(attrs) {
    var flat = {};
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "kia_access_raw" || k === "friendly_name" ||
          k === "icon" || k === "entry_id" || k === "vehicle_name" ||
          k === "account") return;
      flat["vehicle." + k] = attrs[k];
    });
    return flat;
  }

  /**
   * The timer-derived alert context buildState() can't compute alone:
   * how long the car has been home + unplugged, and whether it moved while
   * parked (GPS shifted >= 1000 ft while the odometer stayed put and the car
   * was off -- a tow / theft). `ctx` carries the timers between polls
   * ({_homeUnpluggedSince, _movedSince, _lastParked}, ms) and is updated in
   * place; `st` (needs atHome set) gains homeUnpluggedMin /
   * movedWhileParkedKm / movedWhileParkedMin. `distKm` is core/range.js's
   * haversineKm. One copy for MM and the card (vehicle_state.py has the HA
   * port), so a fix lands everywhere.
   */
  function trackAlertTimers(ctx, st, now, distKm) {
    var homeUnplugged = st.atHome === true && st.plugged !== true;
    if (homeUnplugged && ctx._homeUnpluggedSince == null) ctx._homeUnpluggedSince = now;
    if (!homeUnplugged) ctx._homeUnpluggedSince = null;
    st.homeUnpluggedMin = ctx._homeUnpluggedSince != null
      ? (now - ctx._homeUnpluggedSince) / 60000 : null;

    var p = ctx._lastParked;
    var odoStable = p && st.odometerKm != null && Math.abs(st.odometerKm - p.odo) < 0.1;
    if (odoStable && st.carOn !== true && st.locationLat != null && p.lat != null) {
      var movedKm = distKm(p.lat, p.lon, st.locationLat, st.locationLon);
      if (movedKm != null && movedKm >= 0.3048) { // 1000 ft -- real move, not GPS jitter
        if (ctx._movedSince == null) ctx._movedSince = now;
        st.movedWhileParkedKm = movedKm;
        st.movedWhileParkedMin = (now - ctx._movedSince) / 60000;
      } else {
        ctx._movedSince = null;
        st.movedWhileParkedKm = 0;
        st.movedWhileParkedMin = 0;
      }
    } else {
      // driven, or first sample, or no GPS -- (re)anchor the parked position
      ctx._movedSince = null;
      if (st.locationLat != null && st.odometerKm != null) {
        ctx._lastParked = { lat: st.locationLat, lon: st.locationLon, odo: st.odometerKm };
      }
      st.movedWhileParkedKm = ctx._lastParked ? 0 : null;
      st.movedWhileParkedMin = 0;
    }
    return st;
  }

  return {
    buildState: buildState,
    flatFromAttributes: flatFromAttributes,
    trackAlertTimers: trackAlertTimers
  };
});
