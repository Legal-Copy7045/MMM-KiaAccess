/* node test/card-freshness.test.js
 *
 * KiaAccessCard._freshness(): when the card trusts the state it shows. Unknown or over a day old: a banner,
 * every command asks first, and both buttons of each pair (Lock/Unlock, ...) stay. Recent: no banner, and
 * the card shows only the button that changes the current state.
 */
"use strict";
const assert = require("assert");
const loadCardModule = require("./require-card-module.js");
const { KiaAccessCard } = loadCardModule();

const now = Date.parse("2026-11-30T12:00:00Z");
const known = { locked: true, batteryPct: 72, charging: false };

let f = KiaAccessCard._freshness("2026-11-30T11:00:00Z", known, now);
assert.deepStrictEqual(f, { unsure: false, text: "" }, "an hour-old report is trusted");

f = KiaAccessCard._freshness("2026-11-29T13:00:00Z", known, now);
assert.strictEqual(f.unsure, false, "23 hours is still trusted (a parked car with polling off)");

f = KiaAccessCard._freshness("2026-11-28T10:00:00Z", known, now);
assert.ok(f.unsure && !f.never && /2 days ago/.test(f.text), f.text);

f = KiaAccessCard._freshness("2026-11-29T10:00:00Z", known, now);
assert.ok(f.unsure && /26 hours ago/.test(f.text), f.text);

f = KiaAccessCard._freshness("unknown", known, now);
assert.ok(f.unsure && f.never && /No data/.test(f.text), "no report time: unknown");

f = KiaAccessCard._freshness("2026-11-30T11:00:00Z", { locked: null, batteryPct: null, charging: null }, now);
assert.ok(f.unsure && /No data/.test(f.text), "nothing known about the car: unknown");

// the climate buttons ask first too when the state is unknown or old
{
  const asked = [];
  const realWindow = global.window;
  global.window = Object.assign({}, realWindow, { confirm: (t) => { asked.push(t); return false; } });
  const run = (unsure) => {
    const calls = [];
    const card = Object.assign(Object.create(KiaAccessCard.prototype), {
      _unsure: unsure, _hass: { callService: (d, s) => calls.push(s) }, _tooSoon: () => false,
      _clim: () => ({ temp: 72, duration: 10 }), _climBounds: () => ({ fahrenheit: true }), _tempUnit: () => "F"
    });
    card._startClimate();
    card._stopClimate();
    return calls;
  };
  assert.deepStrictEqual(run(false), ["start_climate", "stop_climate"], "fresh data: sent straight away");
  assert.strictEqual(asked.length, 0);
  assert.deepStrictEqual(run(true), [], "old data: nothing is sent when the person says no");
  assert.strictEqual(asked.length, 2);
  assert.ok(/72 °F for 10 min/.test(asked[0]), asked[0]);
  global.window = realWindow;
}

console.log("all card-freshness tests passed");
