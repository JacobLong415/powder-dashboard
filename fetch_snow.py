#!/usr/bin/env python3
"""Collect forecast, mountain, lift/trail and road data for the Powder Dashboard.

Usage: python fetch_snow.py site/data.json

All remote sources are optional. A failed source is reported in data.json rather
than being silently interpreted as zero snowfall, an open lift, or a safe road.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import io
import os
import math
import re
import sys
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

CFG = json.loads((Path(__file__).parent / "config.json").read_text())
TZ = ZoneInfo(CFG["timezone"])
UTC = timezone.utc
UA = "PowderDashboard/1.1 (personal project; live mountain conditions)"
DAYS_AHEAD = 7
WINDOWS = {"next24": 24, "next72": 72, "next120": 120}
SOURCES = ("open_meteo", "nws")

MTNPOWDER_URL = "https://mtnpowder.com/feed/"
MOUNTAIN_REPORT_URL = "https://www.palisadestahoe.com/mountain-information/mountain-report"
CALTRANS_LCS_URL = "https://cwwp2.dot.ca.gov/data/d3/lcs/lcsStatusD03.json"
CALTRANS_CC_URL = "https://cwwp2.dot.ca.gov/data/d3/cc/ccStatusD03.json"

# Nearby District 3 chain-control points for the approaches to Palisades.
ROAD_COUNTIES = {
    "I-80": {"Placer", "Nevada", "Sierra"},
    "SR-89": {"Placer", "Nevada", "Sierra", "Alpine"},
}
ROAD_TITLES = {
    1: "Smooth Sailing",
    2: "Snow Globe",
    3: "Chain Reaction",
    4: "White-Knuckle Rodeo",
    5: "ABORT MISSION",
}


def get_json(url: str) -> Any:
    req = Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urlopen(req, timeout=35) as resp:
        return json.load(resp)


def hour_key(dt: datetime) -> datetime:
    """Normalize any datetime to the start of its hour, in UTC."""
    return dt.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def parse_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    match = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(match.group()) if match else None


def parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    value = str(value).strip().lower()
    if value in {"true", "yes", "y", "1", "open", "active"}:
        return True
    if value in {"false", "no", "n", "0", "closed", "inactive"}:
        return False
    return None


# ---------- Open-Meteo ----------
def open_meteo() -> dict[str, Any]:
    params = {
        "latitude": CFG["latitude"],
        "longitude": CFG["longitude"],
        "elevation": CFG["elevation_m"],
        "hourly": "snowfall",
        "precipitation_unit": "inch",
        "timezone": "GMT",
        "past_days": 4,
        "forecast_days": DAYS_AHEAD + 1,
    }
    data = get_json("https://api.open-meteo.com/v1/forecast?" + urlencode(params))
    return parse_open_meteo(data, datetime.now(TZ))


def parse_open_meteo(data: dict[str, Any], now: datetime) -> dict[str, Any]:
    zone = ZoneInfo(data.get("timezone", CFG["timezone"]))
    times = [datetime.fromisoformat(t).replace(tzinfo=zone) for t in data["hourly"]["time"]]
    unit = data.get("hourly_units", {}).get("snowfall", "inch").lower()
    factor = 1 / 2.54 if unit == "cm" else 1 if unit in {"inch", "in"} else None
    if factor is None:
        raise ValueError(f"Unexpected snowfall unit: {unit}")
    vals = [v * factor if isinstance(v, (int, float)) else None for v in data["hourly"]["snowfall"]]
    hourly = {hour_key(t): v for t, v in zip(times, vals) if v is not None}
    start = hour_key(now)
    recent = {str(h): window_sum(hourly, start - timedelta(hours=h), h) for h in (24, 48, 72)}
    return {"past24": recent["24"], "recent": recent, "hourly": hourly}


# ---------- National Weather Service ----------
def parse_duration_hours(text: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", text)
    if not m:
        return 1
    d, h, mi = (int(x) if x else 0 for x in m.groups())
    return max(1, d * 24 + h + (1 if mi else 0))


def parse_nws_grid(grid: dict[str, Any]) -> dict[str, Any]:
    """Snowfall values are in mm over multi-hour periods; spread across hours."""
    prop = grid["properties"]["snowfallAmount"]
    unit = prop.get("uom", "wmoUnit:mm")
    hourly: dict[datetime, float] = {}
    for item in prop["values"]:
        if item.get("value") is None:
            continue
        start_s, dur_s = item["validTime"].split("/")
        start = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
        hours = parse_duration_hours(dur_s)
        mm = item["value"] if unit.endswith("mm") else item["value"] * 25.4
        per_hour = mm / 25.4 / hours
        for h in range(hours):
            key = hour_key(start + timedelta(hours=h))
            hourly[key] = hourly.get(key, 0.0) + per_hour
    elev_m = (grid["properties"].get("elevation") or {}).get("value")
    return {"hourly": hourly, "elevation_ft": round(elev_m * 3.28084) if elev_m else None}


def nws() -> dict[str, Any]:
    pt = get_json(f"https://api.weather.gov/points/{CFG['latitude']},{CFG['longitude']}")
    grid = get_json(pt["properties"]["forecastGridData"])
    return parse_nws_grid(grid)


# ---------- Resort-reported base depth ----------
def find_palisades_resort(feed: dict[str, Any]) -> dict[str, Any] | None:
    for resort in feed.get("Resorts", []):
        if str(resort.get("Name", "")).strip().lower() == "palisades tahoe":
            return resort
    return None


def elevation_from_label(label: Any) -> int | None:
    match = re.search(r"(?:el\.?\s*)?(\d[\d,]*)\s*'", str(label or ""), re.I)
    return int(match.group(1).replace(",", "")) if match else None


def parse_snowbase(feed: dict[str, Any]) -> dict[str, Any]:
    resort = find_palisades_resort(feed)
    if not resort:
        raise ValueError("Palisades Tahoe was not present in the MtnPowder feed")
    snow_report = resort.get("SnowReport") or {}
    readings = []
    specs = (
        ("lower", "Lower mountain", "BaseArea", 6200),
        ("upper", "Upper mountain", "MidMountainArea", 8000),
        ("summit", "Peak / Siberia Crest", "SummitArea", 8700),
    )
    for key, label, field, fallback_elevation in specs:
        area = resort.get(field) or snow_report.get(field) or {}
        inches = parse_number(area.get("BaseIn"))
        readings.append({
            "key": key,
            "label": label,
            "station": area.get("Name") or label,
            "elevation_ft": elevation_from_label(area.get("Name")) or fallback_elevation,
            "inches": round(inches, 1) if inches is not None else None,
        })
    return {
        "readings": readings,
        "updated": snow_report.get("LastUpdate") or resort.get("LastUpdate"),
        "source": "MtnPowder / Palisades Tahoe resort report",
        "source_url": MTNPOWDER_URL,
        "resort_updated": resort.get("LastUpdate"),
    }


# ---------- Official JavaScript-rendered MtnFeed report ----------
# Use stable CSS module prefixes, not generated hash suffixes.
REPORT_EXTRACT_JS = r"""() => {
  const text = (row, prefix) =>
    row.querySelector('[class*="' + prefix + '"]')?.textContent.trim() || null;
  const area = row => row.closest('[id$="-section"]')
    ?.querySelector('h1,h2,h3,h4,h5,h6')?.textContent.trim() || null;
  const lifts = [...document.querySelectorAll('#lifts li[class*="Lift_lift__"]')]
    .map(row => ({name:text(row,'Lift_name__'), status:text(row,'Lift_status__'),
      hours:text(row,'Lift_timing__'), area:area(row),
      typeIcon:[...row.querySelectorAll('[class*="Lift_iconLift__"]')].flatMap(e=>[...e.classList]).find(c=>/^fa-(?:lift-|tram-|gondola-|funitel-|magic-carpet-)/.test(c))||null}));
  const trails = [...document.querySelectorAll('#trail-7 li[class*="TrailWidget_trail__"]')]
    .map(row => ({name:text(row,'TrailWidget_name__'), status:text(row,'TrailWidget_status__'),
      area:area(row), difficulty: ["green","blue","black","double-black","terrain-park"].find(d => row.querySelector(".fa-ski-"+d+"-solid") || (d==="terrain-park" && row.querySelector(".fa-terrain-park-solid"))) || null, groomed:!!row.querySelector('.fa-grooming-light')}));
  const fields = {};
  for (const field of document.querySelectorAll('[class*="LabeledItem_component__"]')) {
    const value=field.querySelector('strong')?.textContent.trim();
    const match=field.textContent.trim().match(/^(Conditions|Last 24 Hour|Last 7 Days|Season Total)\s*:/i);
    if (match && value && !(match[1].toLowerCase() in fields)) fields[match[1].toLowerCase()]=value;
  }
  const banner = {};
  for (const row of document.querySelectorAll('[class*="SnowfallBannerWidget_forecastItem__"]')) {
    const label=row.querySelector('h4')?.textContent.trim().toLowerCase();
    const depth=text(row,'SnowfallBannerWidget_snowfallDepth__');
    if(label && depth) banner[label]=depth;
  }
  const station=document.querySelector('[class*="SnowfallBannerWidget_area__"]')?.textContent.trim()||null;
  return {lifts, trails, snowfall:{station,fields,banner},
    groomingLegend: [...document.querySelectorAll('[class*="Legend_legendItem__"]')]
      .some(row => row.querySelector('.fa-grooming-light')),
    updated:document.querySelector('[class*="TitleWidget_container__"] p')
      ?.textContent.trim() || null};
}"""


def collect_rendered_report() -> dict[str, Any]:
    """Render the public report in Chromium; no API key or login."""
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            response = page.goto(MOUNTAIN_REPORT_URL, wait_until="domcontentloaded", timeout=45_000)
            if response is not None and response.status >= 400:
                raise RuntimeError(f"Official report HTTP {response.status}")
            # Closed rows are also present when the accordions are collapsed.
            for selector in ('#lifts li[class*="Lift_lift__"]', '#trail-7 li[class*="TrailWidget_trail__"]'):
                try:
                    page.wait_for_selector(selector, state="attached", timeout=45_000)
                except PlaywrightTimeout:
                    # Preserve an available list when the other widget fails.
                    continue
            payload = page.evaluate(REPORT_EXTRACT_JS)
            if not payload["lifts"] and not payload["trails"]:
                raise RuntimeError("Official report loaded but no lift or trail rows appeared.")
            return payload
        finally:
            browser.close()


LIFT_TYPES = {
    "fa-lift-six-hi-speed-light":"High-speed six-pack",
    "fa-lift-quad-hi-speed-light":"High-speed quad",
    "fa-lift-quad-light":"Quad chair",
    "fa-lift-triple-light":"Triple chair",
    "fa-lift-double-light":"Double chair",
    "fa-funitel-light":"Funitel",
    "fa-tram-light":"Aerial tram",
    "fa-gondola-light":"Gondola",
    "fa-magic-carpet-light":"Magic carpet",
}

def parse_resort_snow(payload):
    raw=payload.get("snowfall") or {}
    fields=raw.get("fields") or {}
    banner=raw.get("banner") or {}
    def depth(value):
        if not isinstance(value,str) or not re.fullmatch(r'\s*\d+(?:\.\d+)?\s*(?:"|in|inches)\s*',value,re.I):
            return None
        return parse_number(value)
    # The default rendered report is labelled with the actual station. Never infer upper-station snowfall.
    station=raw.get("station")
    if not station or not any((fields,banner)):
        return None
    return {"station":station,"last24":depth(fields.get("last 24 hour")),
            "last72":depth(banner.get("72 hours")),"last7days":depth(fields.get("last 7 days")),
            "overnight":depth(banner.get("since lifts closed")),
            "season_total":depth(fields.get("season total")),
            "surface":fields.get("conditions"),"source":"Palisades Tahoe Mountain Report",
            "report_update":payload.get("updated")}

def parse_rendered_report(payload: dict[str, Any]) -> dict[str, Any]:
    """Preserve the official status, name and zone of every valid row."""
    lifts: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    legend = payload.get("groomingLegend") is True
    if not legend:
        errors["grooming_status"] = "The resort grooming legend was not detected."

    def valid(row: Any) -> bool:
        return isinstance(row, dict) and all(
            isinstance(row.get(key), str) and row[key].strip()
            for key in ("area", "name", "status")
        )

    for kind in ("lifts", "trails"):
        seen: set[tuple[str, str]] = set()
        rejected = 0
        for row in payload.get(kind) or []:
            if not valid(row):
                rejected += 1
                continue
            key = (row["area"].strip().casefold(), row["name"].strip().casefold())
            if key in seen:
                continue
            seen.add(key)
            item = {field: row[field].strip() for field in ("area", "name", "status")}
            if kind == "lifts":
                item["hours"] = row.get("hours")
                item["type"] = LIFT_TYPES.get(row.get("typeIcon"))
                lifts.append(item)
            else:
                # Absence of the icon does not prove a trail was never groomed.
                item["difficulty"] = row.get("difficulty")
                item["grooming"] = (
                    "Groomed" if row.get("groomed") is True
                    else "No grooming mark" if legend and row.get("groomed") is False
                    else "Unknown"
                )
                grouped.setdefault(item["area"], []).append(item)
        if rejected:
            errors[kind + "_partial"] = f"{rejected} malformed report rows skipped."
        if not seen:
            errors[kind + "_status"] = "No valid rows returned from official report."

    zones = [{"name": area, "trails": rows} for area, rows in grouped.items()]
    return {
        "lifts": lifts, "zones": zones,
        "reported_snow": parse_resort_snow(payload),
        "counts": {"lifts": len(lifts), "trails": sum(len(z["trails"]) for z in zones)},
        "lift_source": "Palisades Tahoe Mountain Report" if lifts else None,
        "trail_source": "Palisades Tahoe Mountain Report" if zones else None,
        "lift_source_url": MOUNTAIN_REPORT_URL, "trail_source_url": MOUNTAIN_REPORT_URL,
        "collected_at": datetime.now(UTC).isoformat(),
        "report_update": payload.get("updated"),
        "errors": errors,
    }


def fetch_operations() -> tuple[dict[str, Any], dict[str, str]]:
    try:
        operations = parse_rendered_report(collect_rendered_report())
        errors = operations.pop("errors")
        return operations, errors
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        return {
            "lifts": [], "zones": [], "counts": {"lifts": 0, "trails": 0},
            "lift_source": None, "trail_source": None,
            "lift_source_url": MOUNTAIN_REPORT_URL, "trail_source_url": MOUNTAIN_REPORT_URL,
            "collected_at": None, "report_update": None,
        }, {"lift_status": message, "trail_status": message}


# ---------- Caltrans District 3 road chain controls ----------
def road_severity(code: str) -> int | None:
    code = (code or "").strip().upper()
    if code == "R-0":
        return 1
    if code == "W":
        return 2
    if code == "R-1 MODIFIED":
        return 2
    if code == "R-1":
        return 3
    if code in {"R-2", "TS", "TH", "TTA", "TTS", "TTSD", "VM", "MIN", "MAX"}:
        return 4
    if code in {"R-3", "RC", "ROAD CLOSED", "HT", "ESC"}:
        return 5
    return None


def _record_timestamp(record: dict[str, Any]) -> str | None:
    stamp = record.get("recordTimestamp") or {}
    date, time = stamp.get("recordDate"), stamp.get("recordTime")
    if not (date and time):
        return None
    # Caltrans reports local Pacific time; ZoneInfo handles PST/PDT correctly.
    try:
        return datetime.fromisoformat(f"{date}T{time}").replace(tzinfo=TZ).isoformat()
    except ValueError:
        return None


def _route_key(value: Any) -> str:
    route = str(value or "").upper().replace(" ", "")
    return {"CA-89": "SR-89", "89": "SR-89", "80": "I-80"}.get(route, route)


def parse_chain_controls(feed: dict[str, Any]) -> dict[str, Any]:
    records_by_route: dict[str, list[dict[str, Any]]] = {"I-80": [], "SR-89": []}
    if not isinstance(feed.get("data"), list):
        raise ValueError("Invalid chain control feed")
    for wrapper in feed["data"]:
        cc = wrapper.get("cc", wrapper) if isinstance(wrapper, dict) else None
        if not isinstance(cc, dict):
            continue
        location = cc.get("location") or {}
        route = _route_key(location.get("route"))
        if route not in records_by_route:
            continue
        county = str(location.get("county") or "").strip()
        if county and county not in {"Placer", "Nevada"}:
            continue
        if not near_tahoe(route, location):
            continue
        in_service = parse_bool(cc.get("inService"))
        if in_service is not True:
            continue
        status_data = cc.get("statusData") or {}
        code = str(status_data.get("status") or "").strip()
        severity = road_severity(code)
        if severity is None:
            continue
        records_by_route[route].append({
            "code": code,
            "severity": severity,
            "description": status_data.get("statusDescription") or code,
            "location": location.get("locationName") or location.get("nearbyPlace") or "Caltrans checkpoint",
            "nearby_place": location.get("nearbyPlace"),
            "county": county,
            "direction": location.get("direction"),
            "record_timestamp": _record_timestamp(cc),
        })

    routes: dict[str, Any] = {}
    for route, records in records_by_route.items():
        if not records:
            routes[route] = {
                "level": None,
                "title": "Conditions Unverified",
                "status": "No current chain-control records were found for this route segment.",
                "records": [],
                "updated": None,
            }
            continue
        worst = max(records, key=lambda item: item["severity"])
        sorted_records = sorted(records, key=lambda item: (-item["severity"], item["location"]))
        routes[route] = {
            "level": worst["severity"],
            "title": ROAD_TITLES[worst["severity"]],
            "status": worst["description"],
            "code": worst["code"],
            "records": sorted_records[:5],
            "updated": max((item["record_timestamp"] for item in records if item["record_timestamp"]), default=None),
        }
    return {
        "routes": routes,
        "source": "Caltrans District 3 Chain Control feed",
        "source_url": CALTRANS_CC_URL,
        "generated": datetime.now(UTC).isoformat(),
        "method": "Worst active reported chain-control code at Tahoe-area checkpoints only.",
    }


# ---------- Combining ----------
def window_sum(hourly: dict[datetime, float], start: datetime, hours: int) -> float | None:
    values = [hourly.get(start + timedelta(hours=h)) for h in range(hours)]
    return round(sum(values), 2) if all(v is not None for v in values) else None


def daily_sums(hourly: dict[datetime, float]) -> dict[str, float]:
    bins: dict[str, float] = {}
    for key, value in hourly.items():
        date_key = key.astimezone(TZ).date().isoformat()
        bins[date_key] = bins.get(date_key, 0.0) + value
    return bins


def combine(values: Any) -> float | None:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


def build(
    result: dict[str, Any],
    errors: dict[str, str],
    now: datetime,
    snowbase: dict[str, Any] | None = None,
    operations: dict[str, Any] | None = None,
    roads: dict[str, Any] | None = None,
) -> dict[str, Any]:
    start = hour_key(now)
    today = now.date()
    days = [(today + timedelta(days=i)).isoformat() for i in range(DAYS_AHEAD + 1)]
    per_day = {source: daily_sums(result[source]["hourly"]) for source in result}

    windows = {}
    for name, hours in WINDOWS.items():
        per = {
            source: rounded(window_sum(result[source]["hourly"], start, hours)) if source in result else None
            for source in SOURCES
        }
        windows[name] = {"inches": combine(per.values()), **per}

    daily = []
    for date_key in days:
        per = {
            source: rounded(day_forecast(result[source]["hourly"], date_key, start)) if source in result else None
            for source in SOURCES
        }
        daily.append({"date": date_key, "inches": combine(per.values()), **per})

    return {
        "generated": datetime.now(UTC).isoformat(),
        "elevation_ft_open_meteo": round(CFG["elevation_m"] * 3.28084),
        "elevation_ft_nws": result.get("nws", {}).get("elevation_ft"),
        "recent": result.get("open_meteo", {}).get("recent", {}),
        "past24": rounded(result["open_meteo"]["past24"]) if "open_meteo" in result else None,
        "windows": windows,
        "daily": daily,
        "snowbase": snowbase or {"readings": [], "updated": None},
        "operations": operations or {"lifts": [], "zones": [], "counts": {"lifts": 0, "trails": 0}},
        "roads": roads or {"routes": {}, "generated": None},
        "errors": errors,
    }


# Independent clocks; the last successful value survives a failed collection.
def previous_snapshot_url():
    explicit = os.environ.get("POWDER_PREVIOUS_URL")
    if explicit:
        return explicit
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo):
        owner, name = repo.split("/", 1)
        base = f"https://{owner.lower()}.github.io"
        if name.lower() != owner.lower() + ".github.io":
            base += "/" + name
        return base + "/data.json"
    return None
CADENCE = {"forecast": 60, "snowbase": 60, "operations": 5, "roads": 5,
           "weather": 15, "season": 1440}

def rounded(value):
    return round(value, 1) if value is not None else None

def day_forecast(hourly, key, start):
    d = date.fromisoformat(key)
    a = datetime.combine(d, datetime.min.time(), TZ).astimezone(UTC)
    b = datetime.combine(d+timedelta(days=1), datetime.min.time(), TZ).astimezone(UTC)
    a = max(a, start)
    return window_sum(hourly, a, int((b-a).total_seconds()/3600)) if b > a else None

def near_tahoe(route, location):
    # Coordinates are preferable; only specific nearby place names are accepted
    # when the published checkpoint has no usable coordinates.
    lat, lon = parse_number(location.get("latitude")), parse_number(location.get("longitude"))
    if lat is not None and lon is not None and lat != 0 and lon != 0:
        if route == "I-80":
            return 39.25 <= lat <= 39.43 and -120.43 <= lon <= -120.07
        return 39.13 <= lat <= 39.36 and -120.32 <= lon <= -120.10
    name = " ".join(str(location.get(k) or "") for k in ("locationName", "nearbyPlace")).lower()
    if re.search(r"\b(alta|emigrant gap|blue canyon|kingvale|nyack|baxter|auburn|sierra city|sierraville|markleeville|south lake tahoe)\b", name):
        return False
    terms = ("donner", "soda springs", "norden", "truckee", "castle peak") if route == "I-80" else ("tahoe city", "truckee", "olympic valley", "palisades", "alpine meadows", "squaw valley", "river ranch")
    return any(term in name for term in terms)

def collect_forecast():
    result, errors = {}, {}
    for name, fn in (("open_meteo", open_meteo), ("nws", nws)):
        try:
            result[name] = fn()
        except Exception as exc:
            errors[name] = str(exc)
    if not result:
        raise ValueError("Both snowfall forecasts unavailable")
    out = build(result, errors, datetime.now(TZ))
    return {k: out[k] for k in ("windows", "daily", "past24", "recent", "elevation_ft_open_meteo", "elevation_ft_nws")}, errors

def collect_weather():
    # Modelled current conditions at the configured upper mountain point.
    fields = "temperature_2m,apparent_temperature,wind_speed_10m,wind_gusts_10m,weather_code"
    q = {"latitude": CFG["latitude"], "longitude": CFG["longitude"], "elevation": CFG["elevation_m"],
         "current": fields, "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
         "timezone": CFG["timezone"]}
    data = get_json("https://api.open-meteo.com/v1/forecast?" + urlencode(q))
    current = data.get("current") or {}
    if not any(current.get(k) is not None for k in fields.split(",")):
        raise ValueError("No current weather readings")
    return {"weather": {"current": current, "elevation_ft": round(CFG["elevation_m"]*3.28084),
                        "source": "Open-Meteo model", "timezone": CFG["timezone"]}}, {}

def collect_snowbase():
    value = parse_snowbase(get_json(MTNPOWDER_URL))
    if not any(x["inches"] is not None for x in value["readings"]):
        raise ValueError("No resort snow depths reported")
    return {"snowbase": value}, {}

def collect_operations():
    value, errors = fetch_operations()
    if not value.get("lifts") or not value.get("zones"):
        raise ValueError("Incomplete official lift/trail report: " + str(errors))
    return {"operations": value}, errors

def parse_closures(feed):
    if not isinstance(feed.get("data"), list):
        raise ValueError("Invalid closure feed")
    routes = {"I-80": [], "SR-89": []}
    for wrapper in feed["data"]:
        r = wrapper.get("lcs", {})
        c = r.get("closure") or {}
        if parse_bool((c.get("code1097") or {}).get("isCode1097")) is not True:
            continue
        if parse_bool((c.get("code1098") or {}).get("isCode1098")) is not False or parse_bool((c.get("code1022") or {}).get("isCode1022")) is True:
            continue
        loc = r.get("location") or {}
        for prefix in ("begin","end"):
            p = loc.get(prefix) or {}
            route = _route_key(p.get(prefix+"Route"))
            if route not in routes:
                continue
            point = {"latitude":p.get(prefix+"Latitude"), "longitude":p.get(prefix+"Longitude"),
                     "locationName":p.get(prefix+"LocationName"), "nearbyPlace":p.get(prefix+"NearbyPlace")}
            if not near_tahoe(route, point):
                continue
            item = {"id":r.get("index"), "type":c.get("typeOfClosure"), "facility":c.get("facility"),
                    "work":c.get("typeOfWork"), "delay_minutes":parse_number(c.get("estimatedDelay")),
                    "direction":loc.get("travelFlowDirection"), "location":point["locationName"] or point["nearbyPlace"]}
            if not any(x["id"] == item["id"] for x in routes[route]):
                routes[route].append(item)
    return routes

def collect_roads():
    value = parse_chain_controls(get_json(CALTRANS_CC_URL))
    warnings = {}
    try:
        closures = parse_closures(get_json(CALTRANS_LCS_URL))
        for route, items in closures.items():
            info = value["routes"][route]
            info["closures"] = items
            if any(str(c["type"]).lower()=="full" and str(c["facility"]).lower() in {"mainline","conventional hwy"} for c in items):
                info.update(level=5,title=ROAD_TITLES[5],status="Active full roadway closure reported in corridor")
        value["closure_source_url"] = CALTRANS_LCS_URL
    except Exception as exc:
        warnings["closures"] = str(exc)
    return {"roads": value}, warnings

def parse_snotel_csv(body, start, end):
    rows = []
    for row in csv.reader(io.StringIO(body)):
        if len(row) < 2 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", row[0].strip()):
            continue
        key = row[0].strip()
        try:
            val = float(row[1])
        except (ValueError, TypeError):
            continue
        if math.isfinite(val) and val >= 0 and start <= key <= end:
            rows.append({"date": key, "inches": val})
    return sorted(rows, key=lambda x: x["date"])

def collect_season():
    today = datetime.now(TZ).date()
    start = date(today.year if today.month >= 10 else today.year-1, 10, 1).isoformat()
    end = today.isoformat()
    url = f"https://wcc.sc.egov.usda.gov/reportGenerator/view_csv/customSingleStationReport/daily/784:CA:SNTL/{start},{end}/SNWD::value"
    with urlopen(Request(url, headers={"User-Agent": UA}), timeout=35) as resp:
        rows = parse_snotel_csv(resp.read().decode("utf-8-sig"), start, end)
    if not rows:
        raise ValueError("No daily snow depth observations returned by USDA SNOTEL")
    peak = max(rows, key=lambda r:r["inches"])
    return {"season": {"station":"Palisades Tahoe SNOTEL (8,010 ft)", "source_url":url,
                       "series":rows,"current":rows[-1],"peak":peak,
                       "start":start}}, {}

def due(meta, key, now, force=False):
    if force or not meta.get(key, {}).get("collected_at") or meta.get(key, {}).get("error"):
        return True
    try:
        previous = datetime.fromisoformat(meta[key]["collected_at"].replace("Z", "+00:00"))
        return (now-previous).total_seconds() >= (CADENCE[key]-1)*60
    except (ValueError, TypeError):
        return True

def main(out_path: str) -> None:
    now = datetime.now(UTC)
    try:
        url = previous_snapshot_url()
        out = get_json(url + ("&" if "?" in url else "?") + "t=" + str(int(now.timestamp()))) if url else {}
        # Older snapshots have no per-section freshness guarantees.
        if not isinstance(out, dict) or out.get("schema") != 3:
            out = {}
    except Exception:
        out = {}
    meta = out.setdefault("sections", {})
    errors = out.setdefault("errors", {})
    force = os.environ.get("GITHUB_EVENT_NAME") in {"workflow_dispatch", "push"}
    jobs = (("operations", collect_operations), ("roads", collect_roads),
            ("weather", collect_weather), ("forecast", collect_forecast),
            ("snowbase", collect_snowbase), ("season", collect_season))
    # Independent sources run concurrently; a slow snow or weather feed cannot delay
    # the start of lift or road collection. The 5-minute feeds run on every invocation.
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {}
        for key, fn in jobs:
            if key not in {"operations","roads"} and not due(meta, key, now, force):
                continue
            info = meta.setdefault(key, {})
            info["attempted_at"] = datetime.now(UTC).isoformat()
            futures[pool.submit(fn)] = key
        for future in as_completed(futures):
            key = futures[future]
            info = meta[key]
            try:
                values, warnings = future.result()
                out.update(values)
                info["collected_at"] = datetime.now(UTC).isoformat()
                info["error"] = "; ".join(f"{k}: {v}" for k,v in warnings.items()) or None
                errors.pop(key, None)
            except Exception as exc:
                info["error"] = f"{type(exc).__name__}: {exc}"
                errors[key] = info["error"]
                print(key, info["error"], file=sys.stderr)
    out.update(schema=3, generated=datetime.now(UTC).isoformat(),
               workflow={"run_id":os.environ.get("GITHUB_RUN_ID"),
                         "event":os.environ.get("GITHUB_EVENT_NAME"),
                         "started_at":now.isoformat()})
    destination = Path(out_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(out, indent=1, allow_nan=False))
    print(json.dumps({"sections":meta, "errors": sorted(errors)}))

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data.json")
