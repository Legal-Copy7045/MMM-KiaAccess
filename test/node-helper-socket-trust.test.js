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

// ---- webhooks only for an account with a successful fetch; URL logged as origin only ----
{
  const helper = freshHelper(tmpCacheDir());
  const posts = [];
  const realPost = webhook.post;
  webhook.post = (url) => { posts.push(url); return Promise.resolve(500); };
  const hook = { enabled: true, url: "https://hooks.example.invalid/secret-path?token=abc", events: ["unlocked"] };
  const ev = { events: [{ type: "alert", reason: "unlocked", level: "warning" }] };
  try {
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "a@example.invalid", webhook: hook }, ev));
    assert.strictEqual(posts.length, 0, "no webhook before the account has fetched successfully");
    helper.onPayload(helper.identifierFor(Object.assign({}, base, { username: "a@example.invalid" })),
      Object.assign({}, base, { username: "a@example.invalid" }), { vehicle: { VIN: "VIN1" }, _meta: {} });
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "a@example.invalid", webhook: hook }, ev));
    helper.handleWebhook(Object.assign({ region: "USA", brand: "KIA", username: "spoof@example.invalid",
      webhook: { enabled: true, url: "http://127.0.0.1:9/internal", events: ["unlocked"] } }, ev));
    assert.ok(posts.every((u) => u === hook.url), "only the verified account's own webhook is sent: " + posts.join(", "));
    assert.ok(posts.length >= 1, "the verified account's webhook is sent");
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

// ---- Home Assistant source: pinned once per process ----
{
  const helper = freshHelper(tmpCacheDir());
  const fetched = [];
  const realFetch = haSource.fetchFromHA;
  haSource.fetchFromHA = (cfg) => { fetched.push(cfg.url); return new Promise(() => {}); };
  try {
    const ha = (url, id) => ({ source: "homeassistant", vin: id, homeassistant: { mode: "poll", url, token: "t" } });
    helper.handleFetch(ha("http://ha.local:8123", "A"));
    helper.handleFetch(ha("http://10.0.0.5:8080/admin", "B"));
    assert.deepStrictEqual(fetched, ["http://ha.local:8123", "http://ha.local:8123"],
      "a later notification can't point the helper at another address");
    // a second module on the same Home Assistant keeps its own entity
    const realFetch2 = haSource.fetchFromHA;
    const entities = [];
    haSource.fetchFromHA = (cfg) => { entities.push(cfg.entity); return new Promise(() => {}); };
    helper.handleFetch({ source: "homeassistant", vin: "C", homeassistant: { mode: "poll", url: "http://ha.local:8123", token: "t", entity: "sensor.car_two_status" } });
    haSource.fetchFromHA = realFetch2;
    assert.deepStrictEqual(entities, ["sensor.car_two_status"], "each module keeps its own entity");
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
console.log("all node-helper-socket-trust tests passed");
