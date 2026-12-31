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

// Exercise the actual notice parser and date resolver in Pacific time.
function patrol(messages,opts={}) {
 const time=Date.parse(opts.at||"2026-12-30T19:00:00Z");
 class Clock extends Date {
  constructor(...args){super(...(args.length?args:[time]));}
  static now(){return time;}
 }
 const current=new Date(time).toISOString();
 const lifts=["Palisades Peak","Summit Peak"].flatMap((area,i)=>
  Array.from({length:5},()=>({area,status:opts.status?.[i]||"Closed",updated:opts.updated,hours:"8:45 AM – 4:00 PM"})));
 const data={operations:{collected_at:current,reportStamp:opts.feed||current,lifts,
  notice:{messages,stamp:opts.stamp||current},reported_snow:{stamp:current,last24:opts.snow}},
  bulletin:{text:opts.banner,checked:opts.checked||current}};
 return vm.runInNewContext(production+"\nmountainDay(data,date||todayPT(),readNotices(data))",{Date:Clock,data,date:opts.date});
}
test("a dated two-mountain storm closure expires at Pacific midnight",()=>{
 const msg=["Due to severe winter weather, all lift and trail operations at Palisades and Alpine are closed Wednesday, December 30.",
  "<div>Due to a winter storm, Palisades Tahoe will be closed for skiing and riding on Wednesday, December 30.</div>"];
 const p=patrol(msg,{at:"2026-12-31T07:59:00Z",stamp:"2026-12-30T15:14:00Z"});
 assert.equal(p.closed,true);assert.equal(p.stash,"storm");assert.equal(p.jerry,"severe");
 assert.equal(patrol(msg,{at:"2026-12-31T08:00:00Z",stamp:"2026-12-30T15:14:00Z"}).state,null);
 assert.equal(patrol(msg,{date:"2026-12-31"}).state,null);
});
test("closed listings alone are never evidence of a resort closure",()=>{
 assert.equal(patrol([]).state,"unknown");
 assert.equal(patrol([],{at:"2026-12-30T16:44:00Z"}).state,null);
 assert.equal(patrol([],{at:"2026-12-30T16:45:00Z"}).state,"unknown");
 assert.equal(patrol([],{at:"2026-12-31T00:00:00Z"}).state,null);
 assert.equal(patrol([],{status:["Open","Closed"]}).state,null);
 assert.equal(patrol([],{status:["Open","Open"],feed:"2026-12-30T17:30:00Z"}).state,"unknown");
});
test("a provisional Alpine outlook does not extend a Palisades closure",()=>{
 const banner="Palisades mountain operations will remain closed December 31. Limited operations may be possible at Alpine, with significant delays expected. The Village remains open.";
 const p=patrol([],{banner,date:"2026-12-31"});
 assert.deepEqual([...p.sides],["closed","unknown"]);assert.equal(p.state,"partial");
 assert.equal(patrol([],{banner}).closed,false);
 assert.equal(patrol([],{banner,date:"2026-12-31",checked:"2026-12-30T17:30:00Z"}).state,null);
 assert.equal(patrol(["Alpine is closed today."],{status:["Running","Closed"]}).state,"partial");
});
test("stale, hypothetical, ambiguous, local and unrelated closures are ignored",()=>{
 for(const line of ["All lifts may be closed today.","The Village at Palisades Tahoe is closed.","Palisades and Alpine parking is closed.",
 "All lifts are closed Wednesday, December 30, 2025.","Both mountains were closed yesterday.","Palisades and Alpine upper mountain lifts are closed.",
 "All lifts are closed on Friday, December 30.","All lifts are closed after 4 PM.","Palisades and Alpine are not closed."]){
  assert.equal(patrol([line]).closed,false,line);
 }
 assert.equal(patrol(["Both mountains are closed."],{stamp:"2026-12-28T18:00:00Z"}).closed,false);
 assert.equal(patrol([],{banner:"Both mountains are closed today."}).closed,false);
});
test("differentiate delays, holds, conflicting updates and confirmed reopenings",()=>{
 const msg=["All lifts are on wind hold today. We expect to reopen at noon."];
 const hold=patrol(msg);assert.equal(hold.state,"hold");assert.equal(hold.notices[0].update,"We expect to reopen at noon.");
 assert.equal(patrol(["Both mountains will have a delayed opening today."]).state,"delay");
 assert.equal(patrol([],{status:["On Hold","Wind Hold"]}).state,"hold");
 assert.equal(patrol(msg,{status:["Open","Open"]}).state,"conflict");
 assert.equal(patrol(msg,{stamp:"2026-12-30T16:00:00Z",status:["Open","Open"],updated:"2026-12-30T18:45:00Z"}).state,null);
 assert.equal(patrol(["Both mountains are closed.","Both mountains have reopened."]).state,"conflict");
});
test("closure artwork requires a verified reason or fresh snowfall",()=>{
 const msg=["Both mountains are closed today."];
 assert.equal(patrol(msg).stash,"rope");assert.equal(patrol(msg,{snow:4}).stash,"fresh");
 for(const [reason,stash] of [["high winds","wind"],["rain","weather"],["insufficient snow","thin"]])
  assert.equal(patrol(["Both mountains are closed due to "+reason+"."]).stash,stash);
 assert.equal(patrol(["Both mountains are closed for the season."]).jerry,"last");
 assert.equal(patrol(["Both mountains are closed for the rest of the day."]).jerry,"evac");
});
