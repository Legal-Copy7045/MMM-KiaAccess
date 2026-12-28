/* Regenerate docs/car-states.html from the current core/visuals.js.
 *
 *   node docs/build-gallery.js
 *
 * Pure Node, no dependencies. The HTML is self-contained (visuals.js is
 * inlined) and shows every state the car diagram can present, with the
 * animations live. car-states.png is a screenshot of this page.
 */
const fs = require("fs");
const path = require("path");

const visuals = fs.readFileSync(path.join(__dirname, "..", "core", "visuals.js"), "utf8");

const GROUPS = [
  ["Lock (body outline colour)", [
    ["Locked", {}],
    ["Unlocked", { locked: false }],
    ["Lock unknown", { locked: null }],
  ]],
  ["Battery level (centre cell)", [
    ["High charge", { batteryPct: 82 }],
    ["Mid charge", { batteryPct: 35 }],
    ["Low charge", { batteryPct: 8 }],
    ["No battery data", { batteryPct: null }],
  ]],
  ["Charging / plug (rear-right port)", [
    ["Unplugged", {}],
    ["Plugged, not charging", { plugged: true }],
    ["Charging (AC)", { charging: true, batteryPct: 64, chargeKw: 7.4, chargeAmps: 32 }],
    ["Charging (AC, amps estimated)", { charging: true, batteryPct: 64, chargeKw: 11 }],
    ["Charging (120 V, amps estimated)", { charging: true, batteryPct: 64, chargeKw: 1.4 }],
    ["Charging (DC fast)", { charging: true, batteryPct: 41, chargeKw: 150, chargeAmps: 375 }],
    ["Charging (DC fast, amps not reported)", { charging: true, batteryPct: 41, chargeKw: 150 }],
    ["Exporting (V2L / V2X)", { v2l: true, batteryPct: 64 }],
  ]],
  ["Doors, frunk, liftgate", [
    ["A door open", { locked: false, doorFL: true }],
    ["A rear door open", { locked: false, doorRR: true }],
    ["Frunk open", { locked: false, hood: true }],
    ["Liftgate open", { locked: false, trunk: true }],
  ]],
  ["Windows & sunroof", [
    ["A window open (door shut)", { winFL: true }],
    ["Sunroof shut", {}],
    ["Sunroof open", { sunroof: true }],
  ]],
  ["Lights", [
    ["Headlights off", { headlights: false }],
    ["Headlights on", { headlights: true }],
    ["Car off (taillights outline)", { carOn: false }],
    ["Ignition / accessory on", { carOn: true }],
  ]],
  ["Tyres", [
    ["One tyre warning", { tyreFL: true }],
    ["All-tyre warning", { tyreAny: true }],
  ]],
  ["Warning triangle", [
    ["Critical + warnings", { alerts: [
      { level: "critical", label: "Tyre" },
      { level: "warning", label: "12V low" },
      { level: "warning", label: "Door" },
    ] }],
    ["Warning only + charging", { alerts: [{ level: "warning", label: "Service" }],
      charging: true, batteryPct: 41 }],
  ]],
  ["Heaters", [
    ["Defrost (front + rear)", { defrost: true }],
    ["Rear-window heater", { rearHeat: true }],
    ["Side-mirror heaters", { mirrorHeat: true }],
    ["Steering-wheel heater", { steerHeat: true }],
  ]],
  ["Air conditioning", [
    ["Heating", { climate: "heat" }],
    ["Cooling", { climate: "cool" }],
    ["On (direction unknown)", { climate: "on" }],
    ["Heating + set-point", { climate: "heat", airTempC: 21 }],
  ]],
  ["Temperatures & 12V battery", [
    ["Outside temp (thermometer)", { outsideTempC: 3 }],
    ["12V battery — healthy", { car12vPct: 88 }],
    ["12V battery — low", { car12vPct: 42 }],
    ["12V + outside + set-point", { car12vPct: 71, outsideTempC: 3, climate: "heat", airTempC: 22 }],
  ]],
  ["Find the car", [
    ["Lamps flashing amber", { flashing: true }],
  ]],
  ["Powertrain variants (gas / hybrid)", [
    ["Gas — full tank", { powertrain: "gas", fuelPct: 88, batteryPct: null }],
    ["Gas — low fuel", { powertrain: "gas", fuelPct: 12, batteryPct: null }],
    ["Gas — no fuel data", { powertrain: "gas", fuelPct: null, batteryPct: null }],
    ["Hybrid — battery + fuel", { powertrain: "hybrid", batteryPct: 64, fuelPct: 71 }],
    ["Hybrid — charging", { powertrain: "hybrid", batteryPct: 48, fuelPct: 55, charging: true }],
    ["Hybrid — low on both", { powertrain: "hybrid", batteryPct: 9, fuelPct: 14 }],
  ]],
  ["Combined example", [
    ["Cold morning, many states", {
      locked: false, batteryPct: 11, charging: true, doorRR: true, hood: true,
      sunroof: true, headlights: true, carOn: true, tyreFR: true,
      climate: "heat", defrost: true, rearHeat: true, mirrorHeat: true, steerHeat: true,
    }],
  ]],
];

const BASE = { locked: true, batteryPct: 78, carOn: false, headlights: false };
const groupsJson = JSON.stringify(
  GROUPS.map(([title, cards]) => [
    title,
    cards.map(([name, s]) => [name, Object.assign({}, BASE, s)]),
  ])
);

const html = `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>MMM-KiaAccess — car diagram states</title>
<style>
:root{color-scheme:dark}
body{background:#000;color:#e8eaed;font-family:system-ui,'Segoe UI',Roboto,sans-serif;margin:0;padding:28px}
h1{font-weight:300;font-size:19px;margin:0 0 4px}
p.sub{color:#8a8f94;font-size:13px;margin:0 0 22px}
h2{font-weight:600;font-size:13px;color:#9aa0a6;letter-spacing:.06em;text-transform:uppercase;
   margin:26px 0 12px;border-bottom:1px solid #1e1f22;padding-bottom:6px}
.grid{display:flex;flex-wrap:wrap;gap:20px}
.card{background:#0b0b0c;border:1px solid #16171a;border-radius:10px;padding:12px 12px 10px;width:200px}
.card.two{width:330px}.pair{display:flex;gap:6px}.pair>div{flex:1}
.lb{font-size:10px;color:#6b7075;text-align:center;margin-bottom:2px}.lb.ev{color:#4fc3f7}
.card svg{display:block;margin:0 auto;max-width:100%;height:auto}
.t{font-size:12.5px;color:#e8eaed;margin-top:8px;text-align:center}
</style></head><body>
<h1>MMM-KiaAccess — car diagram states &amp; widgets</h1>
<p class="sub">Every state the top-down diagram can present, in both styles (EV9, the default, and classic), plus the optional widgets.
Front of the car is up. Animations play live here; car-states.png is a snapshot.</p>
<div id="out"></div>
<script>${visuals}</script>
<script>
const V = KiaAccessVisuals;
const groups = ${groupsJson};
const out = document.getElementById("out");
function section(title){ const h=document.createElement("h2"); h.textContent=title; out.appendChild(h);
  const g=document.createElement("div"); g.className="grid"; out.appendChild(g); return g; }
function card(g, name, html, two){ const c=document.createElement("div"); c.className="card"+(two?" two":"");
  c.innerHTML = html + '<div class="t">' + name + '</div>'; g.appendChild(c); }

for (const [title, cards] of groups) {
  const g = section(title);
  for (const [name, state] of cards) {
    // "powertrain" selects the centre cell (drive battery / fuel tank /
    // both) -- it's an o{} render option, not a vehicle state flag, but
    // it's simplest to author each card as one flat object above and split
    // it out here rather than thread a second options object through GROUPS.
    const opts = { width: 150 };
    if (state.powertrain) opts.powertrain = state.powertrain;
    card(g, name, '<div class="pair"><div><div class="lb ev">EV9 (default)</div>' + V.carDiagram(state, opts) +
      '</div><div><div class="lb">classic</div>' + V.carDiagram(state, Object.assign({ style: "classic" }, opts)) + "</div></div>", true);
  }
}

// ---- optional widgets ----
const now = Date.now();
const hist = Array.from({ length: 30 }, (_, i) => ({
  t: now - (29 - i) * 864e5, v: 92 - i * 1.4 + (i % 4) * 3
}));
let g = section("Optional widgets");
card(g, "SoC / 12V sparkline", V.sparkline(hist, { width: 200, height: 44 }));
card(g, "Charge progress (64% → 80%)", V.chargeBar(64, 80, { width: 200 }));
card(g, "Range ring", V.rangeRing(64, { centreText: "201 mi" }));
card(g, "Range ring — charging", V.rangeRing(48, { charging: true, centreText: "150 mi" }));
card(g, "Range ring — low", V.rangeRing(9, { centreText: "28 mi" }));
</script></body></html>
`;

fs.writeFileSync(path.join(__dirname, "car-states.html"), html);
console.log("wrote docs/car-states.html");
