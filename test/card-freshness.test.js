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

console.log("all card-freshness tests passed");
