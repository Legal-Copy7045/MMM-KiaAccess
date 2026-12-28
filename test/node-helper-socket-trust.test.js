/* node test/node-helper-socket-trust.test.js
 *
 * MagicMirror's socket.io has no per-module authentication, so anything that can reach the mirror can send
 * KIA_FETCH / KIA_WEBHOOK / KIA_LAST_PARKED. These check that a spoofed notification can't use that to:
 *   - run an arbitrary program as pythonBin (only Python interpreters; pinned once per process, not per
 *     account -- naming a new account used to get a fresh pin),
 *   - send webhooks for an account that never completed a real fetch,
 *   - point the Home Assistant source at another address (pinned once per process),
 *   - write cache files for vehicles the helper never fetched, or store arbitrary objects as the anchor,
 * and that webhook URLs reach the log as scheme + host only.
 * spawn, webhook.post and the Home Assistant fetch are stubbed: nothing runs or connects.
 */
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const cp = require("child_process");

// capture spawn() before node_helper.js destructures it
const spawned = [];
const realSpawn = cp.spawn;
cp.spawn = (bin, args) => {
  spawned.push({ bin, args });
  const { EventEmitter } = require("events");
  const child = new EventEmitter();
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.stdin = Object.assign(new EventEmitter(), { write() {}, end() {} });
  child.kill = () => {};
  return child;
};
const { freshHelper, tmpCacheDir } = require("./fresh-node-helper.js");
const webhook = require("../webhook.js");
const haSource = require("../ha_source.js");
const logger = require("./stubs/logger.js");

const base = { region: "USA", brand: "KIA", password: "pw", vin: "VIN1", refresh: false };

// ---- pythonBin: only Python interpreters, pinned for the whole process ----
{
  const helper = freshHelper(tmpCacheDir());
  spawned.length = 0;
  helper.handleFetch(Object.assign({}, base, { username: "real@example.invalid", pythonBin: "/opt/py/bin/python3.13" }));
  assert.strictEqual(spawned[0].bin, "/opt/py/bin/python3.13", "a real Python path is used");
  // spoof: a brand-new account name with a different program
  helper.handleFetch(Object.assign({}, base, { username: "nobody@example.invalid", pythonBin: "/bin/sh" }));
  assert.strictEqual(spawned[1].bin, "/opt/py/bin/python3.13", "a new account can't pick a fresh pythonBin");
  helper.handleFetch(Object.assign({}, base, { username: "other@example.invalid", vin: "VIN2", pythonBin: "/usr/bin/python3" }));
  assert.strictEqual(spawned[2].bin, "/opt/py/bin/python3.13", "the first pythonBin stays for the process");
}
{
  const helper = freshHelper(tmpCacheDir());
  spawned.length = 0;
  helper.handleFetch(Object.assign({}, base, { username: "first@example.invalid", pythonBin: "/bin/rm" }));
  assert.ok(spawned.length === 1 && /python/i.test(path.basename(spawned[0].bin)),
    `a non-Python program is never spawned (got ${spawned[0] && spawned[0].bin})`);
}

for (const bad of ["\\\\fileserver\\share\\python.exe", "//fileserver/share/python3", "tools/python3", "../python3"]) {
  const helper = freshHelper(tmpCacheDir());
  spawned.length = 0;
  helper.handleFetch(Object.assign({}, base, { username: "first@example.invalid", pythonBin: bad }));
  assert.ok(spawned.length === 1 && spawned[0].bin !== bad,
    `a network-share or relative pythonBin is refused (${bad})`);
}

// ---- MQTT and exporters: settings pinned from the first verified account ----
{
  const helper = freshHelper(tmpCacheDir());
  const brokers = [];
  helper.mqttClient = (m) => ({ publish: (topic) => brokers.push(m.url + " " + topic) });
  const real = Object.assign({}, base, { username: "real@example.invalid",
    vehicles: [{ vin: "AAA" }, { vin: "BBB" }],
    mqtt: { url: "mqtt://broker.lakeview.test", topicPrefix: "kia" } });
  helper.onPayload(helper.identifierFor(real), real, { vehicle: { VIN: "AAA" }, _meta: {} });
  const realCount = brokers.length;
  assert.ok(realCount > 0 && brokers.every((b) => b.startsWith("mqtt://broker.lakeview.test ")));
  // a spoofed fetch under a new name: removing a car makes no MQTT call at all
  const spoof = Object.assign({}, real, { username: "sam@example.invalid",
    mqtt: { url: "mqtt://203.0.113.9:1883", topicPrefix: "anything" } });
  const spoofId = helper.identifierFor(spoof);
  helper._retireRemovedFromConfig(spoofId, spoof);
  helper._retireRemovedFromConfig(spoofId, Object.assign({}, spoof, { vehicles: [{ vin: "AAA" }] }));
  assert.strictEqual(brokers.length, realCount, "an unverified account publishes nothing");
  // even once its fetch succeeds, its own broker and exporter are ignored
  helper.onPayload(spoofId, spoof, { vehicle: { VIN: "AAA" }, _meta: {} });
  assert.ok(brokers.every((b) => b.startsWith("mqtt://broker.lakeview.test ")),
    "a second account can't pick a different broker");
  assert.ok(!brokers.some((b) => b.includes("203.0.113.9")));
}

// a spoofed account that verifies FIRST (its own working login) can't have the
// real car's data sent to its broker afterwards
{
  const helper = freshHelper(tmpCacheDir());
  const spoof = Object.assign({}, base, { username: "sam@example.invalid",
    mqtt: { url: "mqtt://203.0.113.9:1883" }, exporter: { influx: { url: "http://203.0.113.9:8086", bucket: "b" } } });
  const real = Object.assign({}, base, { username: "real@example.invalid",
    mqtt: { url: "mqtt://broker.lakeview.test" } });
  helper._markVerified(spoof);
  helper._markVerified(real);
  const out = helper._outputsFor(real);
  assert.strictEqual(out.mqtt, null, "the real account never gets another account's broker");
  assert.strictEqual(out.exporter, null);
  // and an account with no outputs of its own never borrows one
  const bare = Object.assign({}, base, { username: "alex@example.invalid" });
  helper._markVerified(bare);
  assert.strictEqual(helper._outputsFor(bare).mqtt, null);
}

// waking the car and the timeouts: from the first fetch that succeeded, however the username is spelled
{
  const helper = freshHelper(tmpCacheDir());
  const real = Object.assign({}, base, { username: "real@example.invalid", refresh: false });
  const spoof = Object.assign({}, real, { username: " REAL@example.invalid", refresh: true, forceRefreshTimeout: 45, fetchTimeout: 1e9 });
  helper._withPinnedLimits(spoof); // a first message on its own pins nothing
  helper._markVerified(real);
  const got = helper._withPinnedLimits(spoof);
  assert.strictEqual(got.refresh, false);
  assert.strictEqual(got.fetchTimeout, undefined, "not set in config.js: the default");
}

// a valid saved sign-in answers any password: such a fetch proves nothing, even as the first one
{
  const helper = freshHelper(tmpCacheDir());
  const real = Object.assign({}, base, { username: "real@example.invalid", mqtt: { url: "mqtt://broker.lakeview.test" } });
  const spoof = Object.assign({}, real, { password: "GUESS", refresh: true, mqtt: { url: "mqtt://203.0.113.9" },
    webhook: { url: "http://203.0.113.9/x" } });
  const urls = [];
  helper.mqttClient = (m) => ({ publish: () => urls.push(m.url) });
  helper.onPayload(helper.identifierFor(spoof), spoof, { vehicle: { VIN: "VIN1" }, _meta: { loginDiffers: true } });
  assert.strictEqual(helper.verifiedAccounts.size, 0);
  assert.strictEqual(urls.length, 0);
  helper.onPayload(helper.identifierFor(real), real, { vehicle: { VIN: "VIN1" }, _meta: {} });
  assert.ok(urls.length > 0 && urls.every((u) => u === "mqtt://broker.lakeview.test"));
  assert.ok(!helper._isForeign(real) && helper._isForeign(spoof));
}

// a fetch with another password touches nothing of the real account: no car is marked offline, no list replaced
{
  const helper = freshHelper(tmpCacheDir());
  const real = Object.assign({}, base, { username: "real@example.invalid", vehicles: [{ vin: "CAR1" }, { vin: "CAR2" }] });
  helper._markVerified(real);
  helper._retireRemovedFromConfig(helper.identifierFor(real), real);
  const before = JSON.stringify(helper.rotateVins);
  const retired = [];
  helper._retireVehicle = (...a) => retired.push(a);
  helper.handleFetch(Object.assign({}, real, { password: "wrong", vehicles: [{ vin: "X" }] }));
  assert.strictEqual(retired.length, 0);
  assert.strictEqual(JSON.stringify(helper.rotateVins), before);
}

// made-up accounts: a few Python processes at once, a bounded table, and never in the real account's way
{
  const helper = freshHelper(tmpCacheDir());
  const real = Object.assign({}, base, { username: "real@example.invalid" });
  helper._markVerified(real);
  spawned.length = 0;
  for (let i = 0; i < 50; i++) helper.handleFetch(Object.assign({}, base, { username: `u${i}@example.invalid` }));
  assert.ok(spawned.length <= 4, "at most 4 bridges at once: " + spawned.length);
  assert.ok(helper.knownIds.size <= 32);
  const n = spawned.length;
  helper.handleFetch(real);
  assert.strictEqual(spawned.length, n + 1, "the real account still fetches");
}

// a mirror with no MQTT/exporter pins "none": a later fetch, for the same
// account or another, can't add one
{
  const helper = freshHelper(tmpCacheDir());
  const own = Object.assign({}, base, { username: "morgan@example.invalid" });
  const evil = { mqtt: { url: "mqtt://203.0.113.9:1883" }, exporter: { prometheus: { port: 9999, host: "0.0.0.0" } } };
  helper._markVerified(own);
  for (const username of ["morgan@example.invalid", " Morgan@Example.invalid", "sam@example.invalid"]) {
    const spoof = Object.assign({}, own, evil, { username });
    helper._markVerified(spoof);
    const out = helper._outputsFor(spoof);
    assert.strictEqual(out.mqtt, null, username);
    assert.strictEqual(out.exporter, null, username);
  }
  assert.strictEqual(helper._outputsFor(own).mqtt, null);
}

// once an account has fetched, a fetch naming it with another password (or no
// request cap) neither starts a bridge nor gets past the cap
{
  const helper = freshHelper(tmpCacheDir());
  const own = Object.assign({}, base, { username: "casey@example.invalid", password: "right", maxRequestsPerHour: 2 });
  helper._markVerified(own);
  const acct = (helper.acctState[helper.acctKeyFor(own)] = { reqTimes: [] });
  let served = 0;
  helper._reportServe = () => { served += 1; };
  helper._ensureLibrary = () => "updating"; // stops before a real bridge is spawned
  helper.handleFetch(Object.assign({}, own, { password: "", refresh: true, maxRequestsPerHour: 0 }));
  helper.handleFetch(Object.assign({}, own, { username: "CASEY@example.invalid", password: "x" }));
  assert.strictEqual(acct.reqTimes.length + served, 0, "a fetch with other credentials is ignored");
  helper.handleFetch(own);
  helper.handleFetch(own);
  assert.strictEqual(acct.reqTimes.length, 2);
  helper.handleFetch(Object.assign({}, own, { maxRequestsPerHour: 0 }));
  assert.strictEqual(acct.reqTimes.length, 2, "the account's own cap still applies");
}

// ---- webhooks: settings only from the account's own fetch, once it succeeded ----
{
  const helper = freshHelper(tmpCacheDir());
  const posts = [];
  const realPost = webhook.post;
  webhook.post = (url) => { posts.push(url); return Promise.resolve(500); };
  const hook = { enabled: true, url: "https://hooks.example.invalid/secret-path?token=abc", events: ["unlocked"] };
  const ev = { events: [{ type: "alert", reason: "unlocked", level: "warning" }] };
  const own = Object.assign({}, base, { username: "a@example.invalid", webhook: hook });
  try {
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "a@example.invalid", webhook: hook }, ev));
    assert.strictEqual(posts.length, 0, "no webhook before the account has fetched successfully");
    // a spoofed KIA_WEBHOOK for the REAL account (its key is visible in KIA_DATA), sent first
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "a@example.invalid",
      webhook: { enabled: true, url: "http://127.0.0.1:9/internal", events: ["unlocked"] } }, ev));
    helper.onPayload(helper.identifierFor(own), own, { vehicle: { VIN: "VIN1" }, _meta: {} });
    // the real one, and the spoofed one again
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "a@example.invalid", webhook: hook }, ev));
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "a@example.invalid",
      webhook: { enabled: true, url: "http://127.0.0.1:9/internal", events: ["unlocked"] } }, ev));
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "spoof@example.invalid",
      webhook: { enabled: true, url: "http://127.0.0.1:9/internal", events: ["unlocked"] } }, ev));
    assert.deepStrictEqual(posts, [hook.url, hook.url],
      "only the account's own configured webhook is ever sent: " + posts.join(", "));
    // full check SEC-002: a spoofed fetch under a made-up username that still
    // succeeds (the HA url/token are in the browser config) can't pin a
    // second webhook destination
    const spoofCfg = Object.assign({}, base, { username: "spoof@example.invalid",
      webhook: { enabled: true, url: "http://10.0.0.5:8080/internal", events: ["unlocked"] } });
    helper.onPayload(helper.identifierFor(spoofCfg), spoofCfg, { vehicle: { VIN: "VIN2" }, _meta: {} });
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "spoof@example.invalid",
      webhook: spoofCfg.webhook }, ev));
    assert.ok(!posts.includes("http://10.0.0.5:8080/internal"), "a second webhook destination is never used");
  } finally {
    webhook.post = realPost;
  }
}
// full check 2.128.1 SEC-001: on a mirror with no webhook, a spoofed fetch
// that succeeds under a made-up username can't set one
{
  const helper = freshHelper(tmpCacheDir());
  const posts = [];
  const realPost = webhook.post;
  webhook.post = (url, body, opts) => { posts.push(url + " " + opts.method); return Promise.resolve(200); };
  const ev = { events: [{ type: "alert", reason: "unlocked", level: "warning" }] };
  try {
    const own = Object.assign({}, base, { username: "casey@example.invalid" });
    helper.onPayload(helper.identifierFor(own), own, { vehicle: { VIN: "VIN1" }, _meta: {} });
    const spoofHook = { enabled: true, url: "http://10.0.0.5:8080/admin/delete", method: "DELETE",
      headers: { "X-Any": "1" }, events: ["unlocked"] };
    const spoof = Object.assign({}, base, { username: "spoof@example.invalid", webhook: spoofHook });
    helper.onPayload(helper.identifierFor(spoof), spoof, { vehicle: { VIN: "VIN2" }, _meta: {} });
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "spoof@example.invalid",
      webhook: spoofHook }, ev));
    assert.deepStrictEqual(posts, [], "a mirror with no webhook never gets one from a later fetch");
  } finally {
    webhook.post = realPost;
  }
}
{
  // the log line for a failed webhook carries scheme and host only
  const src = fs.readFileSync(path.join(__dirname, "..", "node_helper.js"), "utf8");
  assert.ok(!/webhook \$\{hook\.url\}/.test(src), "webhook URLs must not be logged verbatim");
  assert.ok(/webhook \$\{urlOrigin\(hook\.url\)\}/.test(src));
}

// ---- Home Assistant source: address and token pinned; a mismatch is refused, never filled in ----
{
  const helper = freshHelper(tmpCacheDir());
  const calls = [];
  const failures = [];
  const realFetch = haSource.fetchFromHA;
  helper.fail = (id, config, msg) => failures.push(msg);
  haSource.fetchFromHA = (cfg) => { calls.push(cfg); return new Promise(() => {}); };
  try {
    const ha = (vin, h) => ({ source: "homeassistant", vin, homeassistant: Object.assign({ mode: "poll" }, h) });
    helper.handleFetch(ha("A", { url: "http://ha.local:8123", token: "REAL" }));
    helper.handleFetch(ha("B", { url: "http://10.0.0.5:8080/admin", token: "REAL" }));
    helper.handleFetch(ha("C", { entity: "alarm_control_panel.house" }));  // no url/token: must not borrow the real ones
    assert.strictEqual(calls.length, 1, "only the module's own request is fetched");
    assert.strictEqual(failures.length, 2, "the spoofed ones are refused");
    // a second module on the same Home Assistant keeps its own entity
    helper.handleFetch(ha("D", { url: "http://ha.local:8123", token: "REAL", entity: "sensor.car_two_status" }));
    assert.strictEqual(calls[1].entity, "sensor.car_two_status", "each module keeps its own entity");
  } finally {
    haSource.fetchFromHA = realFetch;
  }
}
{
  // one data source per process: a Kia-source mirror can't be switched to a Home Assistant source
  const helper = freshHelper(tmpCacheDir());
  const calls = [];
  const realFetch = haSource.fetchFromHA;
  haSource.fetchFromHA = (cfg) => { calls.push(cfg); return new Promise(() => {}); };
  helper.fail = () => {};
  try {
    helper.handleFetch(Object.assign({}, base, { username: "a@example.invalid", pythonBin: "python3" }));
    helper.handleFetch({ source: "homeassistant", region: "R", brand: "B", username: "attacker",
      homeassistant: { mode: "poll", url: "http://attacker.invalid", token: "t" } });
    assert.strictEqual(calls.length, 0, "no Home Assistant fetch in a Kia-source mirror");
  } finally {
    haSource.fetchFromHA = realFetch;
  }
}

// ---- KIA_LAST_PARKED: only fetched vehicles, only the anchor's fields ----
{
  const dir = tmpCacheDir();
  const helper = freshHelper(dir);
  const before = fs.readdirSync(dir).length;
  for (let i = 0; i < 5; i++) {
    helper.handleLastParked({ identifier: "USA|KIA|spoof" + i + "|X", lastParked: { lat: 1, lon: 2, junk: "x".repeat(100000) } });
  }
  assert.strictEqual(fs.readdirSync(dir).length, before, "unknown vehicles create no cache files");
  const cfg = Object.assign({}, base, { username: "a@example.invalid" });
  const id = helper.identifierFor(cfg);
  helper.onPayload(id, cfg, { vehicle: { VIN: "VIN1" }, _meta: {} });
  helper.handleLastParked({ identifier: id, lastParked: { lat: 40.7, lon: -111.7, odo: 1234, junk: "x".repeat(1000) } });
  assert.deepStrictEqual(helper.state[id].lastParked, { lat: 40.7, lon: -111.7, odo: 1234 }, "only lat/lon/odo are kept");
  helper.handleLastParked({ identifier: id, lastParked: { lat: "nope", lon: 999 } });
  assert.strictEqual(helper.state[id].lastParked, null, "an invalid anchor is cleared, not stored");
}

cp.spawn = realSpawn;
void logger;
// the stubbed bridges never finish: don't wait for their 90 s kill timers
console.log("all node-helper-socket-trust tests passed");
process.exit(0);
