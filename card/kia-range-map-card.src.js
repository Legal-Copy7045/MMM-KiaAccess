/* Kia Access - interactive range map card (custom:kia-range-map-card).
 *
 * A Leaflet map (served by the integration itself) centred on the car, showing the reachable
 * driving area as a polygon you can pan / zoom, with a one-way / round-trip
 * toggle and markers for the zones you could reach. The shape is a real
 * road-network isochrone when the reach is <= ~100 km (Geoapify, needs an API
 * key), otherwise a straight-line radius circle - drawn client-side, no call.
 *
 * scripts/sync-core.js bundles this after core/range.js + core/isoline.js.
 */
(function () {
  "use strict";

  var S = self.KiaAccessState;
  var RNG = self.KiaAccessRange;
  var ISO = self.KiaAccessIsoline;

  // Leaflet ships with the integration (custom_components/kia_access/
  // frontend/leaflet/, the unmodified leaflet@1.9.4 dist files) and is
  // served by Home Assistant itself at LEAFLET_URL in __init__.py -- this
  // script runs inside the HA dashboard's own origin, where `hass` and the
  // user's auth token live, so it never loads code from the internet.
  // Subresource Integrity is kept as a second check: the hashes are the
  // published SRI values for the leaflet@1.9.4 release files,
  // so a modified copy is refused. Upgrading Leaflet means new files, a new
  // version here and in LEAFLET_URL, and new hashes, together.
  var LEAFLET_VER = "1.9.4";
  var LEAFLET_BASE = "/kia_access/leaflet-" + LEAFLET_VER + "/";
  var LEAFLET_JS = LEAFLET_BASE + "leaflet.js";
  var LEAFLET_CSS = LEAFLET_BASE + "leaflet.css";
  var LEAFLET_JS_SRI = "sha512-BwHfrr4c9kmRkLw6iXFdzcdWV/PGkVgiIyIWLLlTSXzWQzxuSg4DiQUCpauz/EWjgk5TYQqX/kvn9pG1NpYfqg==";
  var LEAFLET_CSS_SRI = "sha512-Zcn6bjR/8RZbLEpLIeOwNtzREBAJnUKESxces60Mpoj+2okopSAcSUIUOseddDm0cxnGQzxIR7vJgsLZbdLE3w==";

  var _jsPromise = null;
  function loadLeafletJs() {
    if (self.L) return Promise.resolve(self.L);
    if (_jsPromise) return _jsPromise;
    _jsPromise = new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = LEAFLET_JS;
      s.integrity = LEAFLET_JS_SRI;
      s.onload = function () { resolve(self.L); };
      s.onerror = function () { _jsPromise = null; reject(new Error("could not load Leaflet")); };
      document.head.appendChild(s);
    });
    return _jsPromise;
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  // Reads the same dashboard-wide selection the main kia-access-card's
  // vehicle dropdown writes (see VEHICLE_SEL_STORE there) -- this card has
  // no selector UI of its own, but should still follow whichever vehicle
  // the user picked there rather than defaulting to an arbitrary one.
  var VEHICLE_SEL_STORE = "kia-access-selected-vehicle";
  function loadSelectedVehicle() {
    try { return window.localStorage.getItem(VEHICLE_SEL_STORE) || ""; }
    catch (e) { return ""; }
  }

  function findRawEntity(hass, configured) {
    if (configured) return configured;
    var ids = Object.keys(hass.states).filter(function (id) {
      var a = hass.states[id].attributes;
      return id.indexOf("sensor.") === 0 && a && a.kia_access_raw === true;
    }).sort();
    // More than one Kia Access ACCOUNT on this HA instance (not just more
    // than one vehicle): can't safely guess which one is "yours" for this
    // card, so refuse to auto-pick across them -- same rule as the main
    // kia-access-card's vehicle dropdown (see distinctAccounts() there);
    // set entity: explicitly instead.
    var accounts = {};
    ids.forEach(function (id) {
      var a = hass.states[id] && hass.states[id].attributes;
      accounts[(a && a.account) || ""] = 1;
    });
    if (Object.keys(accounts).length > 1) return null;
    var stored = loadSelectedVehicle();
    if (stored && ids.indexOf(stored) !== -1) return stored;
    return ids[0] || null;
  }


  function kmToDisp(km, metric) {
    return metric ? Math.round(km) + " km" : Math.round(km * 0.621371) + " mi";
  }
  // destinations (US zones + calendar events) already computed by the
  // integration and hung on sensor.<vehicle>_range_reach's `pois` attribute
  function reachPois(hass, rawId, cfg) {
    var id = (cfg && cfg.range_reach_entity) ||
      (rawId && rawId.replace(/_status$/, "_range_reach")) || "";
    var st = hass && hass.states && hass.states[id];
    var pois = st && st.attributes && st.attributes.pois;
    if (!Array.isArray(pois)) return [];
    return pois
      .filter(function (p) { return p && p.latitude != null && p.longitude != null; })
      .map(function (p) {
        return { name: p.name, lat: p.latitude, lon: p.longitude, km: p.km };
      });
  }

  var STYLE =
    ".krm-wrap{position:relative}" +
    "#krm-map{width:100%;border-radius:12px;overflow:hidden;background:var(--secondary-background-color,#e5e5e5)}" +
    ".krm-msg{padding:16px;color:var(--secondary-text-color,#727272)}" +
    ".krm-ctl{position:absolute;top:10px;right:10px;z-index:500;display:flex;" +
    "border:1px solid var(--divider-color,rgba(0,0,0,.12));border-radius:14px;overflow:hidden;" +
    "background:var(--card-background-color,#fff);box-shadow:0 1px 4px #0003}" +
    ".krm-ctl button{border:0;background:transparent;color:var(--secondary-text-color,#727272);" +
    "font:inherit;font-size:.8em;padding:5px 11px;cursor:pointer}" +
    ".krm-ctl button[aria-pressed=true]{background:var(--primary-color,#03a9f4);color:var(--text-primary-color,#fff)}" +
    // phones: the toggle and the zoom buttons at least 44x44 px
    "@media (max-width:600px){.krm-ctl button{min-height:44px;padding:10px 14px}" +
    "#krm-map .leaflet-bar a,#krm-map .leaflet-control-zoom a{width:44px;height:44px;line-height:44px}}" +
    ".krm-cap{padding:8px 12px 2px;font-size:.85em;color:var(--secondary-text-color,#727272)}" +
    ".krm-cap b.ok{color:var(--primary-color,#03a9f4)} .krm-cap b.no{color:var(--error-color,#db4437)}" +
    ".krm-car{width:16px;height:16px;border-radius:50%;background:#4ea1ff;" +
    "border:3px solid #fff;box-shadow:0 0 0 6px #4ea1ff44,0 1px 4px #0006}" +
    ".krm-pin{transform:translate(-50%,-100%);text-align:center;white-space:nowrap}" +
    ".krm-pin .d{width:12px;height:12px;border-radius:50% 50% 50% 0;transform:rotate(-45deg);" +
    "margin:0 auto;border:2px solid #fff;box-shadow:0 1px 3px #0007}" +
    ".krm-pin .l{font-size:11px;font-weight:600;background:#000a;color:#fff;" +
    "padding:0 5px;border-radius:5px;margin-top:2px;display:inline-block}" +
    ".krm-pin.ok .d{background:var(--success-color,#4caf50)} .krm-pin.no .d{background:var(--error-color,#e53935)}" +
    ".leaflet-container{font:inherit;background:var(--secondary-background-color,#e5e5e5)}" +
    ".leaflet-bar a{background:var(--card-background-color,#fff);color:var(--primary-text-color,#212121);border-color:var(--divider-color,rgba(0,0,0,.12))}";

  class KiaRangeMapCard extends HTMLElement {
    setConfig(config) {
      this._config = config || {};
      this._rm = Object.assign({}, this._config.range_map || {}, {
        api_key: (this._config.range_map || {}).api_key || this._config.api_key,
        style: (this._config.range_map || {}).style || this._config.style,
        mode: (this._config.range_map || {}).mode || this._config.mode
      });
      this._mode = config && config.default_mode === "round" ? "round" : "one";
      this._built = false;
      this._map = null;
      this._isoCache = {};
      // api_key/tomtom_key sourced from the integration's own Options
      // (kia_access/map_keys, an admin-only websocket command -- see
      // __init__.py's _map_keys_for_entry) when this card's config didn't
      // set them explicitly, so nobody has to duplicate a real API key
      // into Lovelace YAML just to get a routed range map.
      this._fetchedKeys = null;
      this._fetchingFor = null;
      if (!this._root) this._root = this.attachShadow({ mode: "open" });
      if (this._hass) this._render();
    }

    // Fire-and-remember: kicks off the websocket fetch at most once per
    // entry_id, and only when the card config didn't already supply a key
    // itself (an explicit api_key/tomtom_key always wins, no fetch needed).
    _maybeFetchKeys() {
      if (this._rm.api_key || this._rm.tomtom_key) return; // config already set one/both
      if (!this._entryId || !this._hass || !this._hass.connection) return;
      if (this._fetchedKeys !== null || this._fetchingFor === this._entryId) return;
      var self0 = this;
      var entryId = this._entryId;
      this._fetchingFor = entryId;
      this._hass.connection.sendMessagePromise({ type: "kia_access/map_keys", entry_id: entryId })
        .then(function (res) {
          if (self0._entryId !== entryId) return; // vehicle switched mid-flight
          self0._fetchedKeys = res || {};
          // the tile layer is picked once, at first map build (loadLeafletJs()
          // racing this same websocket call) -- if it lost that race and fell
          // back to plain OSM tiles, swap in the styled Geoapify layer now
          // that a key actually arrived, instead of leaving it stuck until a
          // full page reload.
          if (self0._map && self0._L && !self0._rm.api_key && self0._fetchedKeys.api_key) {
            var next = self0._tileLayer(self0._L, self0._fetchedKeys.api_key);
            next.addTo(self0._map);
            if (self0._tiles) self0._map.removeLayer(self0._tiles);
            self0._tiles = next;
          }
          self0._draw(false); // upgrade the range shape from the plain circle
        })
        .catch(function (e) {
          if (self0._entryId !== entryId) return;
          // stop retrying every render -- a permission/network failure here
          // just means the card falls back to its existing circle behavior
          console.warn("kia-range-map-card: could not fetch map keys from the integration", e);
          self0._fetchedKeys = {};
        });
    }

    _tileLayer(L, apiKey) {
      return apiKey
        ? L.tileLayer(
            "https://maps.geoapify.com/v1/tile/" +
              encodeURIComponent(this._rm.style || "osm-bright-grey") +
              "/{z}/{x}/{y}.png?apiKey=" + encodeURIComponent(apiKey),
            { maxZoom: 19, attribution: "&copy; Geoapify, &copy; OpenStreetMap contributors" }
          )
        : L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
            maxZoom: 19,
            attribution: "&copy; OpenStreetMap contributors"
          });
    }

    getCardSize() {
      return Math.max(4, Math.ceil((Number(this._config && this._config.height) || 400) / 50));
    }
    static getStubConfig() { return {}; }

    connectedCallback() {
      var m = this._map;
      if (m) setTimeout(function () { m.invalidateSize(); }, 60);
      if (this._hass && !this._built) this._render();
    }

    set hass(hass) {
      this._hass = hass;
      var entId = findRawEntity(hass, this._config && this._config.entity);
      var st = entId && hass.states[entId];
      var sig = st ? entId + "|" + st.state : "none";
      if (sig === this._sig && this._built) return;
      this._sig = sig;
      this._render();
    }

    _imperial() {
      var c = this._config && this._config.units;
      if (c === "imperial") return true;
      if (c === "metric") return false;
      var us = this._hass && this._hass.config && this._hass.config.unit_system;
      return !!(us && (us.length === "mi" || us.temperature === "°F"));
    }

    _inputs() {
      var hass = this._hass;
      if (!hass) return null;
      var entId = findRawEntity(hass, this._config && this._config.entity);
      var st = entId && hass.states[entId];
      if (!st) return null;
      this._rawId = entId;
      var flat = S.flatFromAttributes(st.attributes);
      this._entryId = st.attributes.entry_id || null;
      this._maybeFetchKeys();
      var fk = this._fetchedKeys || {};
      var lat = Number(flat["vehicle.location_latitude"]);
      var lon = Number(flat["vehicle.location_longitude"]);
      var rk = Number(flat["vehicle.ev_driving_range"]);
      if (!isFinite(rk) || rk <= 0) rk = Number(flat["vehicle.total_driving_range"]);
      if (!isFinite(lat) || !isFinite(lon) || !isFinite(rk) || rk <= 0) return null;
      var o = { factor: this._rm.factor, reservePct: this._rm.reserve_pct };
      return {
        lat: lat, lon: lon,
        oneWay: RNG.reach(rk, Object.assign({}, o, { roundTrip: false })),
        round: RNG.reach(rk, Object.assign({}, o, { roundTrip: true })),
        // explicit card config always wins; otherwise whatever the
        // integration's own Options had (still null on the very first
        // render, before _maybeFetchKeys()'s websocket call resolves --
        // _draw() gets called again once it does)
        apiKey: this._rm.api_key || fk.api_key || null,
        tomtomKey: this._rm.tomtom_key || fk.tomtom_key || null,
        mode: this._rm.mode || "drive"
      };
    }

    _render() {
      var root = this._root;
      if (!root) return;
      var self0 = this;
      var inp = this._inputs();
      if (!inp) {
        root.innerHTML =
          "<ha-card><div class='krm-msg'>Range map: waiting for a GPS fix and a range " +
          "figure from the car…</div></ha-card><style>" + STYLE + "</style>";
        this._built = false;
        this._map = null;
        return;
      }
      if (this._built) { this._draw(); return; }

      var h = Number(this._config.height) || 400;
      var css = document.createElement("link");
      css.rel = "stylesheet";
      css.href = LEAFLET_CSS;
      css.integrity = LEAFLET_CSS_SRI;
      root.innerHTML =
        "<ha-card><div class='krm-wrap'>" +
        "<div id='krm-map' style='height:" + h + "px'></div>" +
        "<div class='krm-ctl'>" +
        "<button data-m='one' aria-pressed='" + (this._mode !== "round") + "'>One way</button>" +
        "<button data-m='round' aria-pressed='" + (this._mode === "round") + "'>Round trip</button>" +
        "</div>" +
        "<div class='krm-cap' data-cap></div>" +
        "</div></ha-card><style>" + STYLE + "</style>";
      root.appendChild(css);
      root.querySelectorAll(".krm-ctl button").forEach(function (b) {
        b.addEventListener("click", function () {
          self0._mode = b.getAttribute("data-m") === "round" ? "round" : "one";
          root.querySelectorAll(".krm-ctl button").forEach(function (x) {
            x.setAttribute("aria-pressed", x === b);
          });
          self0._draw(true);
        });
      });
      this._built = true;

      loadLeafletJs().then(function (L) {
        var el = root.getElementById("krm-map");
        if (!el || self0._map) return;
        self0._L = L;
        self0._map = L.map(el, { zoomSnap: 0.5 });
        // `inp` was captured back at the TOP of this render, before
        // loadLeafletJs() (a script fetch) resolved -- the map-keys
        // websocket call kicked off in that same _inputs() call is a local
        // round-trip to hass's own backend, and in practice almost always
        // resolves FIRST. When it does, self0._fetchedKeys is already
        // populated by the time we get here, but inp.apiKey is a stale
        // snapshot from before that happened (still null/undefined) -- the
        // map would permanently build on plain OSM tiles, and the "upgrade
        // to styled tiles" swap below never gets a chance to fire because
        // self0._map didn't exist yet when the websocket's own .then() ran.
        // Re-derive the freshest known key right here instead of trusting
        // the closed-over `inp`.
        var apiKey = self0._rm.api_key || (self0._fetchedKeys && self0._fetchedKeys.api_key) || inp.apiKey;
        self0._tiles = self0._tileLayer(L, apiKey).addTo(self0._map);
        self0._layers = L.layerGroup().addTo(self0._map);
        self0._draw(true);
        setTimeout(function () { self0._map && self0._map.invalidateSize(); }, 90);
      }).catch(function (e) {
        root.innerHTML =
          "<ha-card><div class='krm-msg'>Range map: " + esc(e.message) +
          " (Leaflet is served by the Kia Access integration — restart Home Assistant after updating it).</div>" +
          "</ha-card><style>" + STYLE + "</style>";
        self0._built = false;
      });
    }

    // -> { ring:[[lon,lat],…], kind:"roads"|"straight" }
    _ring(inp, dist) {
      var self0 = this;
      var circle = { ring: RNG.circleRing(inp.lat, inp.lon, dist), kind: "straight" };
      var key = (inp.tomtomKey ? "t:" : "g:") + ISO.cacheKey(inp.lat, inp.lon, [dist]);
      if (this._isoCache[key]) return Promise.resolve(this._isoCache[key]);
      var save = function (v) { self0._isoCache[key] = v; return v; };
      var geoOrCircle = function () {
        if (!ISO || !inp.apiKey || ISO.pastMax(dist)) return Promise.resolve(circle);
        return fetch(ISO.isoUrl({ apiKey: inp.apiKey, lat: inp.lat, lon: inp.lon, rangesKm: [dist], mode: inp.mode }))
          .then(function (r) { if (!r.ok) throw 0; return r.json(); })
          .then(function (j) {
            var p = ISO.parseIso(j);
            var ring = p.length ? p[p.length - 1].ring : null;
            if (!ring || ring.length < 4) throw 0;
            return { ring: ring, kind: "roads" };
          })
          .catch(function () { return circle; });
      };
      // TomTom first — real road isochrone at any distance
      if (inp.tomtomKey) {
        return fetch(ISO.tomtomUrl({ apiKey: inp.tomtomKey, lat: inp.lat, lon: inp.lon, distanceKm: dist, mode: inp.mode }))
          .then(function (r) { if (!r.ok) throw 0; return r.json(); })
          .then(function (j) {
            var ring = ISO.parseTomtom(j);
            if (!ring) throw 0;
            return save({ ring: ring, kind: "roads" });
          })
          .catch(function () { return geoOrCircle().then(save); });
      }
      return geoOrCircle().then(save);
    }

    _draw(fit) {
      var self0 = this;
      var L = this._L, map = this._map, grp = this._layers;
      if (!L || !map || !grp) return;
      var inp = this._inputs();
      if (!inp) return;
      var hass = this._hass;
      var metric = !this._imperial();
      var mode = this._mode;
      var dist = mode === "round" ? inp.round : inp.oneWay;
      if (!dist) return;

      this._ring(inp, dist).then(function (res) {
        var ring = res.ring;
        grp.clearLayers();
        var latlngs = ring.map(function (p) { return [p[1], p[0]]; });
        var col = mode === "round" ? "#ffb300" : "#4caf50";
        var poly = L.polygon(latlngs, {
          color: col, weight: 2, fillColor: col, fillOpacity: 0.15
        }).addTo(grp);

        L.marker([inp.lat, inp.lon], {
          icon: L.divIcon({ className: "", iconSize: [16, 16], iconAnchor: [8, 8],
            html: "<div class='krm-car'></div>" }),
          interactive: false, keyboard: false
        }).addTo(grp);

        var far = Math.max(inp.oneWay, inp.round || 0) * 1.6;
        var near = reachPois(hass, self0._rawId, self0._config)
          .map(function (z) {
            return {
              z: z,
              km: z.km != null ? z.km : RNG.haversineKm(inp.lat, inp.lon, z.lat, z.lon)
            };
          })
          .filter(function (x) { return x.km != null && x.km <= far; })
          .sort(function (a, b) { return a.km - b.km; })
          .slice(0, 12);
        near.forEach(function (x) {
          var ok = x.km <= dist;
          L.marker([x.z.lat, x.z.lon], {
            icon: L.divIcon({
              className: "", iconSize: [1, 1], iconAnchor: [0, 0],
              html: "<div class='krm-pin " + (ok ? "ok" : "no") + "'><div class='d'></div>" +
                "<div class='l'>" + (ok ? "✓ " : "✗ ") + esc(x.z.name) + "</div></div>"
            })
          }).bindTooltip(esc(x.z.name) + " · " + kmToDisp(x.km, metric), { direction: "top" })
            .addTo(grp);
        });

        if (fit || !self0._fitted) {
          map.fitBounds(poly.getBounds(), { padding: [24, 24] });
          self0._fitted = true;
        }

        var cap = self0._root.querySelector("[data-cap]");
        if (cap) {
          // "Planning reach", not "Range" -- this is the car's raw range
          // AFTER the reserve %/haircut factor (see range.js's reach()),
          // a deliberately conservative trip-planning figure, not the same
          // number as the details table's "Total range" -- worth naming
          // distinctly so the two don't read as a contradiction.
          var head = "Planning reach <b>" + kmToDisp(dist, metric) + "</b>" +
            (mode === "round" ? " there &amp; back" : "") +
            (res.kind === "straight" ? " · straight-line" : " · by road");
          var parts = near.slice(0, 3).map(function (x) {
            var ok = x.km <= dist;
            return "<b class='" + (ok ? "ok" : "no") + "'>" + (ok ? "✓ " : "✗ ") +
              esc(x.z.name) + "</b> " + kmToDisp(x.km, metric);
          });
          cap.innerHTML = head + (parts.length ? " &nbsp;·&nbsp; " + parts.join(" &nbsp;·&nbsp; ") : "");
        }
      });
    }
  }

  if (!customElements.get("kia-range-map-card")) {
    customElements.define("kia-range-map-card", KiaRangeMapCard);
  }
  self.customCards = self.customCards || [];
  self.customCards.push({
    type: "kia-range-map-card",
    name: "Kia Range Map",
    description: "Interactive map of how far the car can drive on the current charge.",
    preview: false
  });
})();
