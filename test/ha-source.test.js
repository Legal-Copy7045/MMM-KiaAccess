/* node test/ha-source.test.js */
const assert = require("assert");
const { fetchFromHA, HaLiveClient } = require("../ha_source.js");

function mockFetch(routes) {
  return async (url) => {
    const path = url.replace(/^https?:\/\/[^/]+/, "");
    if (!(path in routes)) return { ok: false, status: 404, statusText: "Not Found" };
    return { ok: true, status: 200, json: async () => routes[path] };
  };
}

(async () => {
  // auto-detect the summary entity, then build the payload
  global.fetch = mockFetch({
    "/api/states": [
      { entity_id: "sensor.other", attributes: {} },
      {
        entity_id: "sensor.kia_ev9_status",
        attributes: { kia_access_raw: true, ev_battery_percentage: 63, is_locked: "true" }
      }
    ],
    "/api/states/sensor.kia_ev9_status": {
      entity_id: "sensor.kia_ev9_status",
      state: "2026-09-07T10:00:00+00:00",
      last_changed: "2026-09-07T10:00:00+00:00",
      attributes: {
        kia_access_raw: true,
        friendly_name: "Kia EV9 Status",
        account: "USA:KIA:someone@example.com",
        ev_battery_percentage: 63,
        is_locked: "true",
        note: "cached"
      }
    },
    "/api/states/sensor.kia_ev9_range_reach": {
      entity_id: "sensor.kia_ev9_range_reach",
      state: "180",
      attributes: {
        one_way_km: 180, drive_time_source: "tomtom",
        pois: [{ name: "Work", km: 21, duration_min: 34, source: "zone" }]
      }
    }
  });

  const out = await fetchFromHA({ url: "http://ha.local:8123/", token: "T" });
  assert.strictEqual(out.vehicle.ev_battery_percentage, 63);
  assert.strictEqual(out.vehicle.is_locked, "true");
  assert.strictEqual(out.rangeReach.driveTimeSource, "tomtom", "range_reach attached");
  assert.strictEqual(out.rangeReach.pois[0].name, "Work");
  assert.ok(!("friendly_name" in out.vehicle), "cosmetic attrs stripped");
  assert.ok(!("account" in out.vehicle), "the Kia login (account attr) must never reach the payload / MQTT");
  assert.ok(!("kia_access_raw" in out.vehicle));
  assert.strictEqual(out._meta.source, "homeassistant");
  assert.strictEqual(out._meta.haEntity, "sensor.kia_ev9_status");
  assert.strictEqual(out._meta.note, "cached");

  // explicit entity
  const out2 = await fetchFromHA({
    url: "http://ha.local:8123",
    token: "T",
    entity: "sensor.kia_ev9_status"
  });
  assert.strictEqual(out2.vehicle.ev_battery_percentage, 63);

  // range_reach fetch failing must not break the payload
  global.fetch = mockFetch({
    "/api/states/sensor.kia_ev9_status": { attributes: { kia_access_raw: true, ev_battery_percentage: 50 } }
  });
  const out3 = await fetchFromHA({ url: "http://ha.local:8123", token: "T", entity: "sensor.kia_ev9_status" });
  assert.strictEqual(out3.vehicle.ev_battery_percentage, 50);
  assert.ok(!("rangeReach" in out3), "no rangeReach when the sensor 404s");
  global.fetch = mockFetch({
    "/api/states": [
      { entity_id: "sensor.other", attributes: {} },
      { entity_id: "sensor.kia_ev9_status", attributes: { kia_access_raw: true, ev_battery_percentage: 63 } }
    ],
    "/api/states/sensor.kia_ev9_status": {
      state: "2026-09-07T10:00:00+00:00",
      attributes: { kia_access_raw: true, ev_battery_percentage: 41 }
    },
    "/api/states/sensor.kia_ev9_range_reach": { attributes: { pois: [] } }
  });

  // missing config
  await assert.rejects(() => fetchFromHA({ url: "", token: "" }), /needs homeassistant/);

  // no summary entity
  global.fetch = mockFetch({ "/api/states": [{ entity_id: "x", attributes: {} }] });
  await assert.rejects(
    () => fetchFromHA({ url: "http://ha.local:8123", token: "T" }),
    /no Kia Access summary entity/
  );

  // ambiguous auto-discovery: more than one Kia Access account/vehicle on
  // this HA instance and no homeassistant.entity set -- must refuse to
  // silently guess (picking the wrong one would mean showing account A's
  // location/battery/alerts under a MagicMirror instance meant for account
  // B), not just take whichever entity happens to be first in /api/states.
  global.fetch = mockFetch({
    "/api/states": [
      { entity_id: "sensor.account_a_status", attributes: { kia_access_raw: true } },
      { entity_id: "sensor.account_b_status", attributes: { kia_access_raw: true } }
    ]
  });
  await assert.rejects(
    () => fetchFromHA({ url: "http://ha.local:8123", token: "T" }),
    /multiple Kia Access vehicles found.*sensor\.account_a_status.*sensor\.account_b_status/,
    "must name every ambiguous candidate and point at homeassistant.entity, not silently pick one"
  );
  // ...but an explicit homeassistant.entity still resolves cleanly even
  // when the account is ambiguous -- the whole point of the setting
  global.fetch = mockFetch({
    "/api/states/sensor.account_b_status": {
      attributes: { kia_access_raw: true, ev_battery_percentage: 77 }
    }
  });
  const outAmbiguousButExplicit = await fetchFromHA({
    url: "http://ha.local:8123", token: "T", entity: "sensor.account_b_status"
  });
  assert.strictEqual(outAmbiguousButExplicit.vehicle.ev_battery_percentage, 77);

  // ---- HaLiveClient: drive a fake WebSocket through the handshake ----
  const sent = [];
  let fakeWs;
  class FakeWS {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this._l = {};
      fakeWs = this;
    }
    addEventListener(t, fn) { (this._l[t] = this._l[t] || []).push(fn); }
    send(s) { sent.push(JSON.parse(s)); }
    close() { this.readyState = 3; (this._l.close || []).forEach((f) => f()); }
    _emit(obj) { (this._l.message || []).forEach((f) => f({ data: JSON.stringify(obj) })); }
  }
  global.WebSocket = FakeWS;
  global.fetch = mockFetch({
    "/api/states/sensor.kia_ev9_status": {
      entity_id: "sensor.kia_ev9_status",
      state: "2026-09-07T10:00:00+00:00",
      attributes: { kia_access_raw: true, ev_battery_percentage: 41 }
    }
  });

  const payloads = [];
  const live = new HaLiveClient(
    { url: "http://ha.local:8123", token: "T", entity: "sensor.kia_ev9_status" },
    { onPayload: (p) => payloads.push(p), onStatus: () => {} }
  );
  assert.strictEqual(HaLiveClient.supported, true);
  live.start();
  fakeWs._emit({ type: "auth_required" });
  assert.deepStrictEqual(sent[0], { type: "auth", access_token: "T" });
  fakeWs._emit({ type: "auth_ok" });
  await new Promise((r) => setTimeout(r, 10)); // let the async entity resolve run
  const sub = sent.find((m) => m.type === "subscribe_trigger");
  assert.ok(sub && sub.trigger.entity_id === "sensor.kia_ev9_status", "subscribed");
  assert.ok(live.healthy, "healthy after auth_ok + subscribe");
  assert.ok(payloads.some((p) => p.vehicle.ev_battery_percentage === 41), "primed from REST");

  // a state-change event pushes a payload
  fakeWs._emit({
    id: sub.id,
    type: "event",
    event: { variables: { trigger: { to_state: {
      entity_id: "sensor.kia_ev9_status",
      state: "2026-09-07T11:00:00+00:00",
      attributes: { kia_access_raw: true, ev_battery_percentage: 44, is_locked: "false" }
    } } } }
  });
  await new Promise((r) => setTimeout(r, 10)); // _emit awaits the range_reach fetch
  const last = payloads[payloads.length - 1];
  assert.strictEqual(last.vehicle.ev_battery_percentage, 44);
  assert.strictEqual(last.vehicle.is_locked, "false");
  assert.strictEqual(last._meta.via, "push");

  live.stop();
  assert.strictEqual(live.healthy, false, "not healthy after stop");
  delete global.WebSocket;

  // ---- out-of-order enrichment must not regress the emitted state ----
  // Each _emit() awaits an HTTP call (attachRangeReach) before delivering its
  // payload. If an OLDER event's HTTP call resolves AFTER a NEWER event's,
  // the sequence guard must drop the stale one instead of letting it "win".
  {
    const raceSent = [];
    let raceWs;
    class RaceFakeWS {
      constructor(url) {
        this.url = url;
        this.readyState = 1;
        this._l = {};
        raceWs = this;
      }
      addEventListener(t, fn) { (this._l[t] = this._l[t] || []).push(fn); }
      send(s) { raceSent.push(JSON.parse(s)); }
      close() { this.readyState = 3; (this._l.close || []).forEach((f) => f()); }
      _emit(obj) { (this._l.message || []).forEach((f) => f({ data: JSON.stringify(obj) })); }
    }
    global.WebSocket = RaceFakeWS;
    // primeInitial's own attachRangeReach call is what's racing here (finding
    // #2) -- no separate live event needed to reproduce it.
    let rangeReachCalls = 0;
    global.fetch = async (url) => {
      const path = url.replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/states/sensor.kia_ev9_status") {
        return { ok: true, status: 200, json: async () => ({
          entity_id: "sensor.kia_ev9_status",
          state: "2026-09-07T10:00:00+00:00",
          attributes: { kia_access_raw: true, ev_battery_percentage: 50 }
        }) };
      }
      if (path === "/api/states/sensor.kia_ev9_range_reach") {
        rangeReachCalls++;
        // the PRIME's enrichment call (the first one issued) resolves LAST --
        // exactly the "startup: new state -> old state" scenario from finding #2.
        const delayMs = rangeReachCalls === 1 ? 40 : 0;
        await new Promise((r) => setTimeout(r, delayMs));
        return { ok: true, status: 200, json: async () => ({
          entity_id: "sensor.kia_ev9_range_reach", state: "1", attributes: {}
        }) };
      }
      return { ok: false, status: 404, statusText: "Not Found" };
    };

    const racePayloads = [];
    const raceLive = new HaLiveClient(
      { url: "http://ha.local:8123", token: "T", entity: "sensor.kia_ev9_status" },
      { onPayload: (p) => racePayloads.push(p), onStatus: () => {} }
    );
    raceLive.start();
    raceWs._emit({ type: "auth_required" });
    raceWs._emit({ type: "auth_ok" });
    await new Promise((r) => setTimeout(r, 5)); // let subscribe go out; primeInitial is now in flight
    const raceSub = raceSent.find((m) => m.type === "subscribe_trigger");
    assert.ok(raceSub, "subscribed");
    // a live event lands (and fully resolves, incl. its own range-reach call)
    // WHILE primeInitial's slower range-reach call is still pending
    raceWs._emit({
      id: raceSub.id, type: "event",
      event: { variables: { trigger: { to_state: {
        entity_id: "sensor.kia_ev9_status",
        state: "2026-09-07T11:00:00+00:00",
        attributes: { kia_access_raw: true, ev_battery_percentage: 70 }
      } } } }
    });
    await new Promise((r) => setTimeout(r, 60)); // both _emit() calls settle, prime's included
    assert.strictEqual(
      racePayloads[racePayloads.length - 1].vehicle.ev_battery_percentage, 70,
      "the live event must not be regressed by primeInitial's slower-to-resolve enrichment call"
    );
    assert.ok(
      !racePayloads.some((p) => p.vehicle.ev_battery_percentage === 50),
      "primeInitial's stale payload must never be delivered once a live event has superseded it"
    );
    raceLive.stop();
    delete global.WebSocket;
  }

  // a connection failure names the real reason, not Node's bare "fetch failed"
  {
    const failWith = (cause) => async () => { throw new TypeError("fetch failed", { cause }); };
    const ha = { url: "http://ha.local:8123", token: "T", entity: "sensor.kia_ev9_status" };
    global.fetch = failWith(Object.assign(new Error("connect ECONNREFUSED 192.0.2.10:8123"), { code: "ECONNREFUSED" }));
    await assert.rejects(() => fetchFromHA(ha), /can't reach Home Assistant: connection refused .*\[ECONNREFUSED\]/);
    global.fetch = failWith(Object.assign(new Error("getaddrinfo ENOTFOUND ha.local"), { code: "ENOTFOUND" }));
    await assert.rejects(() => fetchFromHA(ha), /host not found .*\[ENOTFOUND\]/);
    global.fetch = failWith({ cause: { code: "CERT_HAS_EXPIRED", message: "certificate has expired" } });
    await assert.rejects(() => fetchFromHA(ha), /certificate has expired \[CERT_HAS_EXPIRED\]/);
    global.fetch = failWith(Object.assign(new Error("something odd"), { code: "EWEIRD" }));
    await assert.rejects(() => fetchFromHA(ha), /something odd \[EWEIRD\]/);
    global.fetch = failWith(undefined);
    await assert.rejects(() => fetchFromHA(ha), /can't reach Home Assistant: fetch failed/);
  }

  console.log("all ha-source tests passed");
})();
