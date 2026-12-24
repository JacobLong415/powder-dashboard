/* Interactive dashboard panels. No data, scores, or webcams are simulated. */
let snapshot = {};
let favorites = new Set();
try { favorites = new Set(JSON.parse(localStorage.getItem("palisades-lifts") || "[]")); } catch {}
const liftKey = lift => JSON.stringify([lift.area, lift.name]);
const num = v => typeof v === "number" && Number.isFinite(v);
const clamp = (v,min,max) => Math.max(min,Math.min(max,v));
const safe = (v,unit="") => num(v) ? Math.round(v*10)/10 + unit : "—";
const sectionStamp = (d,k) => d.sections?.[k]?.collected_at;
const fresh = (d,k,max) => { const t = Date.parse(sectionStamp(d,k)); return Number.isFinite(t) && Date.now()-t < max*60000 && (!d.sections?.[k]?.error || (k==="forecast" && d.sections[k].error.startsWith("nws:") && d.sections[k].attempted_at<=d.sections[k].collected_at)); };
const weatherNames = {0:"Clear",1:"Mostly clear",2:"Partly cloudy",3:"Overcast",45:"Fog",48:"Freezing fog",51:"Light drizzle",53:"Drizzle",55:"Heavy drizzle",56:"Freezing drizzle",57:"Freezing drizzle",61:"Light rain",63:"Rain",65:"Heavy rain",66:"Freezing rain",67:"Freezing rain",71:"Light snow",73:"Snow",75:"Heavy snow",77:"Snow grains",80:"Rain showers",81:"Rain showers",82:"Heavy rain showers",85:"Snow showers",86:"Heavy snow showers",95:"Thunderstorm",96:"Thunderstorm",99:"Thunderstorm"};
function renderWeather(data) {
 const w=data.weather?.current||{}, host=$("weather"); host.replaceChildren();
 const code=weatherNames[w.weather_code]||"Conditions unavailable";
 const main=el("div","weather-main"); main.append(el("span","weather-icon",[71,73,75,77,85,86].includes(w.weather_code)?"❄":w.weather_code===0?"☀": "☁"),el("div","weather-temp",safe(w.temperature_2m,"°")),el("div","weather-desc",code));host.append(main);
 const metrics=el("div","weather-metrics");
 [["Feels like",safe(w.apparent_temperature,"°F")],["Wind",safe(w.wind_speed_10m," mph")],["Gusts",safe(w.wind_gusts_10m," mph")]].forEach(([a,b])=>{const n=el("div","metric");n.append(el("small","",a),el("strong","",b)); metrics.append(n);});host.append(metrics);
 $("weather-note").textContent=data.weather ? `Model estimate at ${data.weather.elevation_ft.toLocaleString()} ft · valid ${String(w.time||"").replace("T"," ")} PT · Open-Meteo` : "Mountain weather unavailable.";
}
function renderRecent(data) {
 const host=$("recent");host.replaceChildren();
 [24,48,72].forEach(h=>{const n=el("div","lead");n.append(el("div","d","Past "+h+" hours"),el("div","v",inches(data.recent?.[h])));host.append(n);});
}
function renderSeason(data) {
 const s=data.season,host=$("season-stats"),chart=$("season-chart");host.replaceChildren();chart.replaceChildren();
 if(!s?.series?.length){host.append(el("p","note","Daily station data is currently unavailable."));return;}
 [["Latest depth",inches(s.current.inches)],["Season peak depth",inches(s.peak.inches)],["Days recorded",String(s.series.length)]].forEach(([l,v])=>{const n=el("div","lead");n.append(el("div","d",l),el("div","v",v));host.append(n);});
 const max=Math.max(1,...s.series.map(r=>r.inches));
 s.series.forEach(r=>{const b=el("div","season-bar");b.style.height=(r.inches/max*100)+"%";b.title=r.date+": "+inches(r.inches);chart.append(b);});
 $("season-note").textContent=`${s.station} · latest observation ${s.current.date} · peak ${s.peak.date}. Depth, not cumulative snowfall. USDA NRCS.`;
}
const tiers={
 powder:[["Dirt Patrol",0,"Little or no powder potential; verify skiable access"],["Rock Ski Roulette",20,"Rough powder prospects"],["Groomer Day",30,"Better odds on corduroy"],["Fresh Tracks",55,"Some worthwhile fresh snow"],["Face Shot Factory",80,"Excellent powder potential"],["Bottomless Bliss",93,"Exceptional powder potential"]],
 jerry:[["Ghost Town",0,"Lower estimated crowd pressure"],["Local's Lap",20,"Light expected pressure"],["Jerry Season",40,"Moderate expected pressure"],["Pizza Party",60,"High expected pressure"],["Goggle Gap Apocalypse",80,"Very high expected pressure"]]
};
function scoreFor(kind,d,now=new Date()){
 const w=d.weather?.current||{}, snow=d.recent?.[24], lifts=d.operations?.lifts||[];
 const pt=new Intl.DateTimeFormat("en-US",{timeZone:"America/Los_Angeles",weekday:"short",month:"numeric",day:"numeric",hour:"numeric",hourCycle:"h23"}).formatToParts(now);
 const part=k=>pt.find(p=>p.type===k)?.value, hour=+part("hour"), month=+part("month"), day=+part("day");
 const operating=hour>=9&&hour<16;
 const open=lifts.filter(l=>statusKind(l.status)==="open").length;
 if(kind==="powder"){
   if(!fresh(d,"forecast",150)||!fresh(d,"weather",45)||!num(snow)||!num(w.temperature_2m)||!num(w.wind_gusts_10m))return {error:"Current snowfall estimate, temperature and gusts are required. Try again after a successful update."};
   if(operating&&fresh(d,"operations",25)&&lifts.length&&lifts.every(l=>statusKind(l.status)==="closed"))return {score:5,why:"All reported lifts are closed during typical operating hours."};
   const snowPts=clamp(snow/12,0,1)*65, cold=clamp((40-w.temperature_2m)/15,0,1)*20, wind=clamp((55-w.wind_gusts_10m)/40,0,1)*15;
   return {score:Math.round(snowPts+cold+wind),why:`Modelled 24h snow ${safe(snow,'"')} · ${safe(w.temperature_2m,"°F")} · gusts ${safe(w.wind_gusts_10m," mph")}. Snow 65%, temperature 20%, wind 15%. Not a guarantee of access or snow quality.`};
 }
 if(!fresh(d,"forecast",150)||!num(snow))return {error:"A recent snowfall estimate is required for the crowd-pressure model."};
 const weekend=["Sat","Sun"].includes(part("weekday")), holiday=(month===12&&day>=24)||(month===1&&day<=2);
 const demand=clamp(snow/12,0,1)*30;
 let total=15+(weekend?25:0)+(holiday?20:0)+demand;
 let capacity="Capacity not included (outside typical ski hours or operations unavailable).";
 if(operating&&fresh(d,"operations",25)&&lifts.length&&lifts.every(l=>["open","closed","hold","scheduled"].includes(statusKind(l.status)))){
   total+=(1-open/lifts.length)*25;capacity=`${open}/${lifts.length} listed lifts open; lower capacity adds pressure.`;
 }
 return {score:Math.round(clamp(total,0,100)),why:`${weekend?"Weekend":"Weekday"} · ${holiday?"holiday period · ":""}${safe(snow,'"')} modelled fresh snow. ${capacity} An estimate, not measured crowds or lift waits.`};
}
function snowConfetti(host){if(matchMedia("(prefers-reduced-motion: reduce)").matches)return;for(let i=0;i<48;i++){const p=el("i","flake",i%3?"❄":"✦");p.style.setProperty("--x",Math.random()*100+"%");p.style.setProperty("--delay",Math.random()*0.8+"s");p.style.setProperty("--duration",1.3+Math.random()*1.6+"s");host.append(p);setTimeout(()=>p.remove(),3900);}}
function calculate(kind){
 const button=$(kind+"-button"), host=$(kind+"-result"), result=scoreFor(kind,snapshot);
 host.replaceChildren(); if(result.error){host.append(el("p","note err",result.error));return;}
 button.disabled=true;const board=el("div","score-board"), value=el("div","score-number","0"), desc=el("div","score-title","Reading mountain signals…");board.append(value,desc);host.append(board);
 const start=performance.now(), duration=matchMedia("(prefers-reduced-motion: reduce)").matches?0:1200;
 function frame(t){
 const f=duration?Math.min(1,(t-start)/duration):1;value.textContent=Math.round(result.score*(1-Math.pow(1-f,3)))+"/100";
 if(f<1){requestAnimationFrame(frame);return;}
 const picked=tiers[kind].filter(x=>result.score>=x[1]).at(-1);
 desc.textContent=picked[0];board.dataset.kind=kind;board.dataset.high=String(result.score>=80);
 const list=el("div","tier-list");tiers[kind].forEach(x=>{const item=el("div","tier"+(x===picked?" selected":""));item.append(el("strong","",x[0]),el("small","",x[1]+"+ · "+x[2]));list.append(item);});host.append(list,el("p","note",result.why),el("p","note","Calculated at "+new Date().toLocaleTimeString()+" · recalculate for newer data."));button.disabled=false;if(kind==="powder"&&result.score>=80)snowConfetti(board);
 }requestAnimationFrame(frame);
}
const cams=[["Palisades Base","EMB_ZIGI00000147"],["Palisades Scope","EMB_EIFC0000015B"],["Siberia","EMB_OBCE00000ECB"],["Far East","EMB_EMST000001C4"],["Alpine Peak","EMB_VPAY0000014C"],["Alpine Race","EMB_KIYV000003C2"],["Alpine Chalet","EMB_FPOI000010AB"],["Alpine panorama","roundshot"]];
function cameraSetup(){const select=$("camera-select");cams.forEach(([name,id])=>{const o=el("option","",name);o.value=id;select.append(o);});function play(){const id=select.value;const frame=el("iframe","camera-frame");frame.src=id==="roundshot"?"https://palisadestahoe.roundshot.com/alpine/#/":"https://relay.ozolio.com/pub.api?cmd=embed&oid="+encodeURIComponent(id);frame.title=select.selectedOptions[0].text;frame.allow="autoplay; fullscreen";frame.allowFullscreen=true;$("camera").replaceChildren(frame);$("camera-status").textContent="Player opened · "+new Date().toLocaleTimeString();}select.addEventListener("change",play);$("camera-play").addEventListener("click",play);}
function sectionAges(){
 document.querySelectorAll("[data-clock]").forEach(n=>{const k=n.dataset.clock, info=snapshot.sections?.[k]||{}, stamp=info.collected_at, threshold=({operations:20,roads:20,weather:45,forecast:150,snowbase:150,season:2880})[k];const age=(Date.now()-Date.parse(stamp))/60000;const stale=Number.isFinite(age)&&age>threshold;n.textContent=(info.error?"Source issue · ":stale?"Stale · ":"")+"Collected "+ageText(stamp);n.classList.toggle("err",!!info.error||stale);n.title=info.error||"";});
}
function enhancedRender(data){
 const old=snapshot;snapshot=data;
 const changed=k=>sectionStamp(old,k)!==sectionStamp(data,k)||old.schema!==data.schema;
 if(changed("weather"))renderWeather(data);
 if(changed("forecast")){renderForecast(data);renderRecent(data);}
 if(changed("snowbase"))renderSnowbase(data.snowbase);
 if(changed("operations")){renderLifts(data.operations);renderZones(data.operations);}
 if(changed("roads"))renderRoads(data.roads);
 if(changed("season"))renderSeason(data);
 sectionAges();
 const issues=Object.entries(data.sections||{}).filter(([k,v])=>v.error).map(([k])=>k);
 $("updated").textContent="Latest published snapshot · "+ageText(data.generated);
 $("status").textContent=issues.length?"Source issues: "+issues.join(", ")+". Last successful data may be shown.":"Section timestamps show the last successful collection.";
 $("status").className="note"+(issues.length?" err":"");
}
$("powder-button").addEventListener("click",()=>calculate("powder"));
$("jerry-button").addEventListener("click",()=>calculate("jerry"));
["trail-search","trail-groomed","trail-open","trail-difficulty"].forEach(id=>$(id).addEventListener(id==="trail-search"?"input":"change",()=>renderZones(snapshot.operations)));
cameraSetup();
