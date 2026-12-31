#!/usr/bin/env python3
"""Collect forecast, mountain, lift/trail and road data for the Powder Dashboard.

Usage: python fetch_snow.py site/data.json

All remote sources are optional. A failed source is reported in data.json rather
than being silently interpreted as zero snowfall, an open lift, or a safe road.
"""
from __future__ import annotations

import json
import html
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
        "hourly": "snowfall,temperature_2m,apparent_temperature,cloud_cover,wind_speed_10m,wind_gusts_10m,weather_code,visibility,shortwave_radiation",
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "timezone": "GMT",
        "past_days": 4,
        "forecast_days": DAYS_AHEAD + 1,
    }
    base = "https://api.open-meteo.com/v1/forecast?"
    try:
        data = get_json(base + urlencode(params))
    except Exception:
        # Keep the existing snowfall service usable if an optional weather field fails.
        params["hourly"] = params["hourly"].split(",shortwave_radiation")[0]
        try:
            data = get_json(base + urlencode(params))
        except Exception:
            params["hourly"] = "snowfall"
            data = get_json(base + urlencode(params))
    return parse_open_meteo(data, datetime.now(TZ))


def parse_open_meteo(data: dict[str, Any], now: datetime) -> dict[str, Any]:
    zone = ZoneInfo(data.get("timezone", CFG["timezone"]))
    times = [datetime.fromisoformat(t).replace(tzinfo=zone) for t in data["hourly"]["time"]]
    unit = data.get("hourly_units", {}).get("snowfall", "inch").lower()
    factor = 1 / 2.54 if unit == "cm" else 1 if unit in {"inch", "in"} else None
    if factor is None:
        raise ValueError(f"Unexpected snowfall unit: {unit}")
    vals = [v * factor if isinstance(v, (int, float)) else None for v in data["hourly"]["snowfall"]]
    # The model's amount at 10:00 is for 09:00–10:00. All existing window
    # consumers use the start of the interval, including NWS grid comparisons.
    hourly = {hour_key(t)-timedelta(hours=1): v for t, v in zip(times, vals) if v is not None}
    start = hour_key(now)
    recent = {str(h): window_sum(hourly, start - timedelta(hours=h), h) for h in (24, 48, 72)}
    try:
        ski_weather = day_outlooks(data, now)
    except (ValueError, KeyError, TypeError, IndexError):
        ski_weather = {}
    return {"past24": recent["24"], "recent": recent, "hourly": hourly, "ski_weather": ski_weather}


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
CADENCE = {"forecast": 30, "snowbase": 60, "operations": 5, "roads": 5,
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
    out["ski_weather"] = result.get("open_meteo", {}).get("ski_weather", {})
    return {k: out[k] for k in ("ski_weather", "windows", "daily", "past24", "recent", "elevation_ft_open_meteo", "elevation_ft_nws")}, errors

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

def station_history(today, rows):
    # One station, one element, one calendar date. Never interpolate missed days.
    key = today.isoformat()
    samples = {r["date"]:r["inches"] for r in rows if r["date"][4:]==key[4:]}
    return {"date":key, "depth":samples.get(key), "years":[
        {"year":year,"inches":samples.get(str(year)+key[4:])}
        for year in range(today.year-1,today.year-11,-1)]}

def collect_season():
    today = datetime.now(TZ).date()
    start = date(today.year if today.month >= 10 else today.year-1,10,1).isoformat()
    end = today.isoformat()
    for since in (str(today.year-10)+"-01-01",start):
        url = f"https://wcc.sc.egov.usda.gov/reportGenerator/view_csv/customSingleStationReport/daily/784:CA:SNTL/{since},{end}/SNWD::value"
        try:
            with urlopen(Request(url, headers={"User-Agent": UA}), timeout=35) as resp:
                all_rows = parse_snotel_csv(resp.read().decode("utf-8-sig"), since, end)
            rows = [r for r in all_rows if r["date"]>=start]
            if not rows:
                raise ValueError("No daily snow depth observations returned by USDA SNOTEL")
            break
        except Exception:
            if since == start:
                raise
    peak = max(rows, key=lambda r:r["inches"])
    return {"season": {"station":"Palisades Tahoe SNOTEL · 784", "source_url":url,
                       "series":rows,"current":rows[-1],"peak":peak,
                       "history":station_history(today,all_rows), "start":start}}, {}

def due(meta, key, now, force=False):
    if force or not meta.get(key, {}).get("collected_at") or meta.get(key, {}).get("error"):
        return True
    try:
        previous = datetime.fromisoformat(meta[key]["collected_at"].replace("Z", "+00:00"))
        if key=="season" and now.astimezone(TZ).date()!=previous.astimezone(TZ).date():
            return True
        return (now-previous).total_seconds() >= (CADENCE[key]-1)*60
    except (ValueError, TypeError):
        return True

# Jerry Index 2.0. Dates and observations are sourced. Weights are project estimates.
# Only use dated evidence within its publication season. Never roll a pass rule forward.
CALENDAR_REFS = {
    "Federal holidays": "https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/",
    "San Francisco (winter)": "https://www.sfusd.edu/announcements/2026-12-17-winter-break-2026",
    "Sacramento City": "https://www.scusd.edu/families/academic-calendars",
    "Oakland": "https://resources.finalsite.net/images/v1782757441/ousdorg/f6utnrwbugohv0jjxre4/ENGLISH-OUSD-Calendar-2026-272.pdf",
    "Palo Alto": "https://resources.finalsite.net/images/v1728448938/pausdorg/wrwwwr7oxxyenp7ysq7a/SchoolYearCalendar2026-27.pdf",
    "San José": "https://resources.finalsite.net/images/v1752527482/sjusdorg/aiso1sbnfr5n1sdq46dn/2026-2027SJUSDStudentCalendar.pdf",
    "Washoe (balanced)": "https://resources.finalsite.net/images/v1782862820/washoeschoolsnet/klr8ydkbz96ll9ncz8gm/2026-27SCHOOLCALENDARS.pdf",
    "Ikon Base": "https://www.ikonpass.com/en/help/blackout-dates/what-are-the-ikon-base-pass-blackout-dates",
    "Opening weekend": "https://www.palisadestahoe.com/events-and-activities/events-calendar/opening-day",
    "Pain McShlonkey Classic": "https://www.palisadestahoe.com/events-and-activities/events-calendar/pain-mcshlonkey-classic",
    "Mothership Classic": "https://www.palisadestahoe.com/events-and-activities/events-calendar/mothership-classic",
    "Mountain Report": MOUNTAIN_REPORT_URL,
    "Weather model": "https://open-meteo.com/en/docs",
    "Roads": "https://quickmap.dot.ca.gov/",
    "Parking reservations": "https://www.palisadestahoe.com/plan-your-visit/pre-arrival-guide",
}
SCHOOL_BREAKS = {
    "San Francisco (winter)": [(1221,101)],
    "Sacramento City": [(1123,1127),(1221,104),(322,329)],
    "Oakland": [(1123,1127),(1221,104),(329,402)],
    "Palo Alto": [(1123,1127),(1221,104),(211,212),(405,409)],
    "San José": [(1125,1127),(1221,101),(215,219),(405,409)],
    "Washoe (balanced)": [(1125,1127),(1218,104),(322,402)],
}
JERRY_EVENTS = {"2026-11-21":("Opening weekend",5),"2026-11-22":("Opening weekend",5),
                "2027-03-20":("Pain McShlonkey Classic",4),"2027-03-21":("Mothership Classic",4)}

def easter_sunday(year):
    a, b, c = year % 19, year // 100, year % 100
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19*a + b - d - g + 15) % 30
    l = (32 + 2*e + 2*(c//4) - h - c%4) % 7
    m = (a + 11*h + 22*l) // 451
    x = h+l-7*m+114
    return date(year, x//31, x%31+1)

def jerry_calendar(day):
    def nth(month, weekday, n):
        first = date(day.year, month, 1)
        return first + timedelta(days=(weekday-first.weekday())%7 + 7*(n-1))
    md = 100*day.month+day.day
    covered = date(2026,11,1) <= day <= date(2027,5,31)
    schools = [name for name, ranges in SCHOOL_BREAKS.items() if covered and
               any((a<=md<=b if a<=b else md>=a or md<=b) for a,b in ranges)]
    holiday, points = "Regular calendar", 0
    if 1226<=md<=1231: holiday,points="Christmas week",30
    elif md in (1223,1224): holiday,points="Christmas arrivals",25
    elif md==1225: holiday,points="Christmas Day",15
    elif md in (101,102): holiday,points="New Year",24
    elif 1219<=md<=1222: holiday,points="Early holiday travel",18
    elif -2<=(day-nth(1,0,3)).days<=0: holiday,points="MLK weekend",27
    elif -2<=(day-nth(2,0,3)).days<=0: holiday,points="Presidents’ weekend",30
    elif 1<=(day-nth(2,0,3)).days<=4: holiday,points="Presidents’ week",27
    elif 0<=(day-nth(11,3,4)).days<=3: holiday,points="Thanksgiving weekend",15
    elif -2<=(day-easter_sunday(day.year)).days<=0: holiday,points="Easter weekend",14
    school_points=[0,3,7,12,18,22,22][len(schools)]
    if school_points>points: holiday,points="School breaks",school_points
    blackout=covered and (1226<=md<=1230 or md in (116,117,213,214))
    return holiday, points, schools, blackout, covered

def valid_amount(x):
    return type(x) in (float,int) and math.isfinite(x) and x>=0

def day_outlooks(data, now):
    """Use GMT model hours. Snow ends at 09:00 Pacific and includes exactly 24 intervals."""
    h,units=data['hourly'],data.get('hourly_units',{})
    if units.get('snowfall') not in ('inch','in','cm'):
        return {}
    factor=1/2.54 if units['snowfall']=='cm' else 1
    times=[datetime.fromisoformat(t).replace(tzinfo=UTC) for t in h['time']]
    def at(key,i):
        vals=h.get(key) or []
        val=vals[i] if i<len(vals) else None
        return val if type(val) in (int,float) and math.isfinite(val) else None
    def visibility_m(j):
        value=at('visibility',j)
        if not valid_amount(value): return None
        if units.get('visibility')=='ft': return round(value*0.3048,1)
        return value if units.get('visibility')=='m' else None
    snow={t:at('snowfall',i)*factor for i,t in enumerate(times) if valid_amount(at('snowfall',i))}
    weather_units=all(units.get(k) in v for k,v in {
        'temperature_2m':('°F',),'apparent_temperature':('°F',),'wind_speed_10m':('mp/h','mph'),
        'wind_gusts_10m':('mp/h','mph'),'cloud_cover':('%',)}.items())
    result={}
    for i in range(8):
        day=now.astimezone(TZ).date()+timedelta(days=i)
        nine=datetime(day.year,day.month,day.day,9,tzinfo=TZ).astimezone(UTC)
        rows=[j for j,t in enumerate(times) if nine<=t<=nine+timedelta(hours=6)]
        r={'snow9':window_sum(snow,nine-timedelta(hours=23),24)}
        keys=('temperature_2m','apparent_temperature','wind_speed_10m','wind_gusts_10m','cloud_cover','weather_code')
        rows=[j for j in rows if all(at(k,j) is not None for k in keys)]
        if weather_units and len(rows)>=6:
            def avg(k): return round(sum(at(k,j) for j in rows)/len(rows),1)
            codes=[at('weather_code',j) for j in rows]
            vis=[visibility_m(j) for j in rows if visibility_m(j) is not None]
            r.update(temp=avg('temperature_2m'),feels=avg('apparent_temperature'),
                     wind=avg('wind_speed_10m'),gust=max(at('wind_gusts_10m',j) for j in rows),
                     cloud=avg('cloud_cover'), hours=len(rows),
                     visibility=min(vis) if len(vis)>=6 else None,
                     wet=sum(51<=c<=67 or 80<=c<=82 for c in codes),
                     storm=any(c>=95 or c in (65,67,82) for c in codes),
                     snowy=sum(c in (71,73,75,77,85,86) for c in codes))
        if weather_units:
            def point(j):
                code = at('weather_code',j)
                return dict(hour=times[j].astimezone(TZ).hour, temp=at('temperature_2m',j),
                            wind=at('wind_speed_10m',j), gust=at('wind_gusts_10m',j),
                            visibility=visibility_m(j),
                            sun=at('shortwave_radiation',j) if units.get('shortwave_radiation') in ('W/m²','W/m2') else None,
                            cloud=at('cloud_cover',j), code=code,
                            wet=int(51<=code<=67 or 80<=code<=82))
            # Keep the original 9–3 Jerry aggregation intact. Stash uses a separate 4 PM endpoint.
            points=[point(j) for j,t in enumerate(times) if nine<=t<=nine+timedelta(hours=7)
                    and all(at(k,j) is not None for k in keys)]
            midnight=datetime(day.year,day.month,day.day,tzinfo=TZ).astimezone(UTC)
            night=[at('temperature_2m',j) for j,t in enumerate(times) if midnight<=t<nine]
            r['timeline']=points
            if len(night)==(nine-midnight).total_seconds()/3600 and None not in night:
                r.update(low=min(night),freeze_hours=sum(v<=32 for v in night))
        result[day.isoformat()]=r
    return result

def weather_appeal(w):
    if 'cloud' not in w: return None,"Daytime weather unavailable"
    if w['storm'] or w['wet']>=3 or w['gust']>=55 or w['feels']<0: return 0,"Storm, heavy wind or bitter cold"
    if w['gust']>=38 or w['feels']<12 or (w.get('visibility') is not None and w['visibility']<500): return 2,"Wind, cold or poor visibility"
    if w['wet']: return 2,"Rain or drizzle"
    if w['snowy']: return 3,"Snow during ski hours"
    if w['cloud']<=20 and w['wind']<=12 and w['gust']<=25 and 15<=w['feels']<=48 and w['temp']<=50: return 10,"Bluebird"
    if w['cloud']<=35: return 8,"Mostly clear"
    if w['cloud']<=70: return 6,"Partly cloudy"
    return 4,"Overcast"

def lift_profile(l):
    """Only associate recognized lift names or explicit resort groups with a side."""
    name=re.sub('[^a-z0-9]','',l['name'].lower())
    area=l.get('area','').lower()
    if name.startswith(('summit','roundhouse','sherwood','alpinebowl','scott','lakeview','treelinecirque','meadow','subway','kangaroo','yellow','bigcarpet','smallcarpet')):
        side='Alpine'
    elif name.startswith(('kt22','funitel','thefunitel','aerialtram','reddog','resortchair','headwall','siberia','granitechief','shirley','goldcoast','silverado','bigblue','fareast','olympiclady','emigrant','mountainrun','baileys','firstventure','exhibition','winner')):
        side='Palisades'
    elif 'palisades' in area: side='Palisades'
    elif 'alpine' in area or 'summit peak' in area: side='Alpine'
    else: side=None
    weight=3 if name.startswith(('kt22','funitel','thefunitel','aerialtram','reddog','resortchair','summit','roundhouse')) else 2 if name.startswith(('sherwood','scott','headwall','siberia','granitechief','shirley','goldcoast','silverado','alpinebowl','treelinecirque','basetobase')) else 1
    return name,side,weight

def lift_state(text):
    t=text.strip().lower()
    if re.search(r'closed for (the )?season|seasonal closure|not scheduled|not operating today|summer only',t): return 'off'
    if re.search(r'wind|weather|hold|delayed|avalanche|patrol|mechanical',t): return 'hold'
    if t in ('open','running','operating'): return 'open'
    if re.match(r'^(closed|closure|offline)\b',t): return 'closed'
    if re.search('scheduled|expected|opening|planned',t): return 'planned'
    return 'unknown'

def lift_pressure(rows):
    counted=[r for r in rows if r[3] in ('open','hold','closed')]
    if len(counted)<3 or len(counted)<.75*len(rows): return None
    opened=[r for r in counted if r[3]=='open']
    fraction=sum(r[2] for r in opened)/sum(r[2] for r in counted)
    points=next(p for limit,p in [(0.9,0),(.8,2),(.7,4),(.6,6),(.5,8),(.4,10),(.3,12),(0,15)] if fraction>=limit)
    return dict(points=points,percent=round(100*fraction,1),open=len(opened),total=len(counted))

def snow_points(n):
    return next(p for threshold,p in [(24,20),(18,19),(12,17),(9,14),(6,11),(4,7),(2,4),(0.0000001,1),(0,0)] if n>=threshold)

def jerry_fresh(out,key,now,minutes):
    meta=out.get('sections',{}).get(key,{})
    try:
        age=(now-datetime.fromisoformat(meta['collected_at'])).total_seconds()
        return 0<=age<=minutes*60 and (not meta.get('error') or str(meta['error']).startswith('nws:') and meta.get('attempted_at','')<=meta['collected_at'])
    except (KeyError,ValueError,TypeError): return False

def build_jerry(out, instant):
    """Produce dated scores and a small rolling memory, independent of any viewer."""
    now=instant.astimezone(TZ)
    today=now.date()
    key=today.isoformat()
    prev=out.get('jerry') or {}
    prior=prev.get('memory') or {}
    memory={k:v for k,v in prior.items() if (today-timedelta(days=7)).isoformat()<=k<=key}
    current=memory.setdefault(key,{})
    # Discard old recaps that inferred a resort closure from zero running lifts.
    if current.get('recap',{}).get('closed'):
        current.pop('recap',None)
    stamp=now.isoformat()
    live=9<=now.hour<16
    morning=now.hour<9
    op=out.get("operations") or {}
    op_ok=jerry_fresh(out,'operations',now,30)
    fc_ok=jerry_fresh(out,'forecast',now,150)
    report=op.get('reported_snow') or {}
    snow24=report.get('last24') if op_ok else None
    snow72=report.get('last72') if op_ok else None
    modeled=out.get('recent',{}).get('24') if fc_ok else None
    rows=[(*lift_profile(l),lift_state(l['status'])) for l in op.get('lifts',[]) if op_ok]
    rows=[r for r in rows if r[3]!='off']
    seasonal={name for k,v in memory.items() for name in v.get('active',[])}
    if live and rows:
        active=set(current.get('active',[]))|{r[0] for r in rows if r[3] in ('open','hold')}
        current['active']=sorted(active)
        seasonal.update(active)
        current['observed']=True
        if now.hour>=11:
            current['held']=sorted(set(current.get('held',[])) | {r[0] for r in rows if r[3]=='hold' and r[2]>=2})
            current['ran']=sorted(set(current.get('ran',[])) | {r[0] for r in rows if r[3]=='open'})
    # Until enough observations exist, exclude only explicit seasonal/non-scheduled closures.
    learned=sum(bool(v.get('observed')) for k,v in memory.items() if k<key)>=3
    usable=[r for r in rows if not (learned and r[3]=='closed' and r[0] not in seasonal)]
    cap=lift_pressure(usable) if live and len(rows)>=8 else None
    # A hold on every lift is not confirmation of a day-long closure.
    all_held=bool(cap and not cap['open'])
    if all_held: cap=None
    sides={}
    if cap:
        for side in ('Palisades','Alpine'):
            detail=lift_pressure([r for r in usable if r[1]==side])
            if detail: sides[side]=detail
    yesterday=memory.get((today-timedelta(days=1)).isoformat(),{})
    reopened=(set(yesterday.get('held',[]))-set(yesterday.get('ran',[]))) & {r[0] for r in rows if r[3]=='open'}
    # Separate access data for Stash. A missing sample must not become zero access.
    out["stash_access"]=dict(date=key,asof=stamp,overall=cap,sides=sides,
        none_open=bool(live and len(rows)>=8 and all(r[3] in ('closed','hold') for r in rows)),
        major_open=sum(r[2]>=2 and r[3]=='open' for r in rows) if live else None,
        reopened=len(reopened) if live else None)
    def estimate(offset):
        day=today+timedelta(days=offset)
        iso=day.isoformat()
        mode=('Forecast' if offset else 'Morning forecast' if morning else 'Daytime assessment' if live else 'Evening estimate')
        view=dict(date=iso,asof=stamp,mode=mode)
        weather=out.get('ski_weather',{}).get(iso,{}) if fc_ok else {}
        wx,sky=weather_appeal(weather)
        access=cap if offset==0 else None
        official=offset==0 and valid_amount(snow24)
        snow=snow24 if official else modeled if offset==0 else weather.get('snow9')
        source='Resort 24h' if official else 'Modeled 24h' if not offset else 'Model · 24h to 9 AM'
        if not offset and out["stash_access"]["none_open"]:
            return dict(view,error="No confirmed daytime lift access for a crowd estimate.")
        if not valid_amount(snow):
            return dict(view,error="Waiting for a fresh snowfall report or a complete 24-hour model window.")
        if offset and wx is None:
            return dict(view,error="Waiting for a complete daytime forecast.")
        holiday,hp,schools,blackout,covered=jerry_calendar(day)
        weekday=[4,0,1,3,9,15,12][day.weekday()]
        sp=snow_points(snow)
        delayed=bool(not offset and live and reopened and official and valid_amount(snow72) and snow72-snow>=12)
        bonus=min(5,20-sp) if delayed else 0
        lp=access['points'] if access else None
        parts=[]
        def add(label,points,maximum):
            parts.append(dict(label=label,points=points,max=maximum))
        add('Baseline',10,10)
        add(day.strftime('%A'),weekday,15)
        add(holiday,hp,30)
        add(f'{source} · {snow:.1f}″',sp,20)
        if bonus: add('Reopened after a reported hold',bonus,5)
        add(sky,wx,10)
        add(f"Weighted lift access · {access['percent']:g}%" if access else 'Lift pressure',lp,15)
        if wx==10 and snow>=12: add('Bluebird powder day',5,5)
        if blackout: add('Ikon Base blackout',-4,8)
        event=JERRY_EVENTS.get(iso)
        if event: add(event[0],event[1],10)
        if not offset and now.hour<16 and jerry_fresh(out,'roads',now,15):
            # Chain controls and individual lane closures are not full corridor closures.
            blocked=[route for route,item in out.get('roads',{}).get('routes',{}).items() if
                     any(str(c.get('type')).lower()=='full' and str(c.get('facility')).lower() in ('mainline','conventional hwy')
                         for c in item.get('closures',[]))]
            if blocked: add('Caltrans full closure · '+', '.join(blocked),-3*len(blocked),10)
        total=sum(p['points'] for p in parts if p['points'] is not None)
        def clip(v): return max(0,min(100,v))
        by_side={}
        if access:
            for name,a in sides.items():
                by_side[name]=dict(a,score=clip(total-lp+a['points']) if a['open'] else None)
        high=official and access and wx is not None and covered and len(sides)==2
        confidence='High' if high else 'Low' if (wx is None or offset>=3 or (not offset and not official and not access) or (live and not offset and not access) or (not offset and now.hour>=16)) else 'Moderate'
        lead=("The holiday season is bringing the cods." if hp>=15 and day.month in (12,1) and (day.month==12 or day.day<=2)
              else "School’s out. The rental racks are on notice." if hp and schools
              else "The long weekend has entered the lift line." if hp
              else "Weekend warriors are in the mix." if weekday>=12 else "A weekday gives the mountain some breathing room.")
        if blackout: lead+=' Ikon Base restrictions trim four points.'
        if event: lead+=f' {event[0]} may bring extra visitors.'
        if snow>=12: lead+=" A foot of fresh snow could bring out the powder hounds."
        elif lp and lp>=8: lead+=" Limited lift access could bunch up the lines."
        elif wx==10: lead+=" Blue skies could tempt a few more skiers."
        notes=[]
        if wx is not None:
            notes.append(f"9 AM–3 PM PT · {weather['temp']:g}°F, feels like {weather['feels']:g}°F · {weather['cloud']:g}% cloud · peak gust {weather['gust']:g} mph.")
        if schools: notes.append("Published breaks · "+", ".join(schools)+". Only the larger of school and holiday points counts.")
        if bonus: notes.append("A major lift seen on hold yesterday afternoon is open today, with at least 12″ in the earlier 24–72 hour window.")
        if all_held and not offset: notes.append('No open lifts confirmed. Check the official report before relying on this estimate.')
        if not access: notes.append("Lift pressure omitted. No future closures assumed." if offset or morning else "No reliable daytime lift sample for this calculation.")
        else: notes.append(f"{access['open']} of {access['total']} counted lifts open. "+("Closed lifts unobserved in the past week are excluded." if learned else "Building a lift history. Only explicit seasonal and unscheduled closures are excluded from the closed count."))
        if not covered: notes.append("School, event and pass dates are outside the verified 2026–27 calendar window and omitted.")
        if not offset and now.hour>=16: notes.append("No saved daytime score yet. This estimate uses the available snow and weather inputs.")
        return dict(view,score=clip(total),raw=total,parts=parts,why=lead,notes=notes,confidence=confidence,
                    sides=by_side,snow=round(snow,1),sky=sky,schools=schools,blackout=blackout,
                    sources={k:out['sections'][k].get('collected_at') for k in ('operations','forecast','roads')
                        if k in out.get('sections',{}) and ((k=='operations' and (official or access)) or
                          (k=='forecast' and (not official or wx is not None)) or
                          (k=='roads' and any(p['label'].startswith('Caltrans') for p in parts)))})
    days=[estimate(i) for i in range(7)]
    # Do not replace a daytime sample with the general shutdown at the end of the day.
    if live and (now.hour,now.minute)<=(15,30) and not days[0].get('error'):
        if cap and cap['open'] and days[0]['sky']!='Daytime weather unavailable':
            current['recap']=days[0]
    if now.hour>=16 and current.get('recap'):
        days[0]=dict(current['recap'],mode="Evening recap")
    return dict(version=2,days=days,memory=memory,refs=CALENDAR_REFS,generated=stamp)


def parse_bulletin(page: str) -> str:
    """Read only the official report's alert banner. Ignore nav and marketing copy."""
    alert = re.search(r'<h3\b[^>]*class=["\'][^"\']*\balert-content\b[^"\']*["\'][^>]*>(.*?)</h3>',
                      page, flags=re.I | re.S)
    if not alert:
        return ""
    body = re.sub(r"<a\b[^>]*>.*?</a>", " ", alert[1], flags=re.I | re.S)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())[:1200]


def collect_bulletin():
    req = Request(MOUNTAIN_REPORT_URL, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    with urlopen(req, timeout=15) as resp:
        text = parse_bulletin(resp.read().decode("utf-8", "replace"))
    return {"bulletin": {"text": text, "checked": datetime.now(UTC).isoformat()}}, {}


def main(out_path: str) -> None:
    now = datetime.now(UTC)
    try:
        url = previous_snapshot_url()
        out = {}
        if url:
            try:
                out = get_json(url + ("&" if "?" in url else "?") + "t=" + str(int(now.timestamp())))
            except Exception:
                out = get_json(url)
        # Older snapshots have no per-section freshness guarantees.
        if not isinstance(out, dict) or out.get("schema") != 3:
            out = {}
    except Exception:
        out = {}
    meta = out.setdefault("sections", {})
    errors = out.setdefault("errors", {})
    force = os.environ.get("GITHUB_EVENT_NAME") in {"workflow_dispatch", "push"}
    out.pop("bulletin", None)  # Never re-date a cached banner.
    jobs = (("bulletin", collect_bulletin), ("operations", collect_operations), ("roads", collect_roads),
            ("weather", collect_weather), ("forecast", collect_forecast),
            ("snowbase", collect_snowbase), ("season", collect_season))
    # Independent sources run concurrently; a slow snow or weather feed cannot delay
    # the start of lift or road collection. The 5-minute feeds run on every invocation.
    with ThreadPoolExecutor(max_workers=7) as pool:
        futures = {}
        for key, fn in jobs:
            retry_station = (key=="season" and (out.get("season",{}).get("history") or {}).get("depth") is None
                             and not jerry_fresh(out,"season",now,180))
            if key not in {"operations","roads","bulletin"} and not due(meta, key, now, force or retry_station):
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
    out.pop("stash_access",None)
    try:
        out["jerry"] = build_jerry(out, datetime.now(UTC))
    except Exception as exc:
        print("Jerry Index unavailable:", exc, file=sys.stderr)
        out["jerry"] = {"version": 2, "days": [], "memory": (out.get("jerry") or {}).get("memory", {}) if isinstance(out.get("jerry"), dict) else {}}
    destination = Path(out_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(out, indent=1, allow_nan=False))
    print(json.dumps({"sections":meta, "errors": sorted(errors)}))

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data.json")
