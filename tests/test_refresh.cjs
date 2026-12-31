// Exercise the production refresh pipeline with deterministic, mocked feeds.
// Extract its inline functions rather than duplicating the scoring logic in tests.
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const test = require("node:test");

const html = readFileSync(join(__dirname, "..", "index.html"), "utf8");
function between(start, end) {
  const a = html.indexOf(start), b = html.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, "Missing production refresh code: " + start);
  return html.slice(a, b);
}
const production = [
  between("const todayPT = () => {", "const ageText = stamp => {"),
  between("const num = v =>", "async function source(url,csv=false){"),
  between("function parseMountain(feed){", "function updateSnow(){"),
  between("const calendarRefs=", "function scoreFor(kind,d){"),
  between("async function load(manual=false){", '$("refresh-all").onclick=()=>load(true);')
].join("\n");

const now = Date.parse("2026-12-29T18:00:00Z");
const stamp = new Date(now).toISOString();
const day = "2026-12-29";
class FixedDate extends Date {
  constructor(...args) { super(...(args.length ? args : [now])); }
  static now() { return now; }
}

async function refresh({ missingTrails = false, incompleteSnowfall = false } = {}) {
  const mountain = { Resorts: [{
    Name: "Palisades Tahoe", LastUpdate: stamp,
    SnowReport: { LastUpdate: stamp, MidMountainArea: {
      Name: "Upper mountain", Last24HoursIn: "8", Last72HoursIn: "13", BaseIn: "50"
    }},
    CurrentConditions: { MidMountain: {
      Name: "Upper mountain", FeedSavedTime: stamp, TemperatureF: "25",
      WindGustsMph: "10", Conditions: "Clear"
    }},
    MountainAreas: [{
      Name: "Palisades Peak", Lifts: [{ Name: "Headwall Express", Status: "Open" }],
      Trails: missingTrails ? [] : [{ Name: "Example trail", Status: "Open" }]
    }]
  }] };
  const time = Array.from({ length: 24 * 9 }, (_, i) =>
    new Date(now + (i - 24) * 3600000).toISOString().slice(0, 16));
  const fill = v => time.map(() => v);
  const forecast = {
    utc_offset_seconds: 0,
    hourly_units: { snowfall: "inch", temperature_2m: "°F", apparent_temperature: "°F",
      wind_speed_10m: "mph", wind_gusts_10m: "mph", cloud_cover: "%", visibility: "m" },
    hourly: { time, snowfall: time.map((_, i) => incompleteSnowfall && i !== 24 ? null : 0.1),
      temperature_2m: fill(25), apparent_temperature: fill(20), wind_speed_10m: fill(5),
      wind_gusts_10m: fill(12), cloud_cover: fill(10), weather_code: fill(0), visibility: fill(5000) }
  };
  // A synthetic active road closure verifies that independent safety data reaches paintDashboard.
  const lanes = { data: [{ lcs: {
    index: "test-closure", recordTimestamp: { recordEpoch: now / 1000 },
    closure: { typeOfClosure: "Full", facility: "Mainline",
      code1097: { isCode1097: "true" }, code1098: { isCode1098: "false" } },
    location: { begin: { beginRoute: "I-80", beginLatitude: "39.3",
      beginLongitude: "-120.3", beginLocationName: "Synthetic checkpoint" } }
  }}] };
  const nodes = new Map(), errors = [];
  let painted;
  const context = {
    Date: FixedDate,
    console: { error: e => errors.push(String(e)) },
    source: async url => {
      if (url.includes("mtnpowder")) return mountain;
      if (url.includes("gfs_seamless")) return forecast;
      if (url.includes("lcsStatusD03")) return lanes;
      if (url.includes("dot.ca")) return { data: [] };
      if (url.includes("wcc.sc")) return day + ",32\n";
      if (url.includes("data.json")) return {};
      throw Error("Mock source unavailable");
    },
    pending: null, lastAttempt: 0, lastCheck: "",
    shortPT: () => stamp, sectionAges() {}, chime() {},
    $: id => {
      if (!nodes.has(id)) nodes.set(id, {
        textContent: "", classList: { add() {}, remove() {} }, setAttribute() {}, click() {}
      });
      return nodes.get(id);
    },
    paintDashboard(data, issues) { painted = { data, issues }; }
  };
  vm.createContext(context);
  vm.runInContext(production, context, { filename: "index.html (refresh functions)" });
  await vm.runInContext("load()", context);

  assert.deepEqual(errors, []);
  assert.equal(nodes.get("refresh-note").textContent, "Partial refresh");
  assert.ok(painted, "Independent panels must reach paintDashboard");
  assert.equal(painted.data.roads.routes["I-80"].level, 5);
  assert.equal(painted.data.season.current.inches, 32);
  assert.ok(Number.isFinite(painted.data.jerry.days[0].score));
  return painted;
}

test("missing trails do not block the refresh or discard verified snowfall", async () => {
  const { data, issues } = await refresh({ missingTrails: true });
  assert.ok(issues.includes("Lift / trail report"));
  assert.equal(data.sections.operations, undefined);
  assert.equal(data.operations.reported_snow.last24, 8);
  assert.equal(data.jerry.days[0].sources.operations, data.sections.recent.collected_at);
  assert.ok(Number.isFinite(data.daily[0].inches));
});

test("incomplete snowfall forecast does not block a valid weather-based estimate", async () => {
  const { data, issues } = await refresh({ incompleteSnowfall: true });
  assert.ok(issues.includes("Forecast"));
  assert.equal(data.sections.forecast, undefined);
  assert.equal(data.jerry.days[0].sky, "Bluebird");
  assert.ok(!Object.hasOwn(data.jerry.days[0].sources, "forecast"));
  assert.equal(data.jerry.days[0].sources.operations, data.sections.recent.collected_at);
});
