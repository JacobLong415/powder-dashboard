#!/usr/bin/env python3
"""Collect forecast, mountain, lift/trail and road data for the Powder Dashboard.

Usage: python fetch_snow.py site/data.json

All remote sources are optional. A failed source is reported in data.json rather
than being silently interpreted as zero snowfall, an open lift, or a safe road.
"""
from __future__ import annotations

import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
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
        "timezone": CFG["timezone"],
        "past_days": 2,
        "forecast_days": DAYS_AHEAD + 1,
    }
    data = get_json("https://api.open-meteo.com/v1/forecast?" + urlencode(params))
    return parse_open_meteo(data, datetime.now(TZ))


def parse_open_meteo(data: dict[str, Any], now: datetime) -> dict[str, Any]:
    times = [datetime.fromisoformat(t).replace(tzinfo=TZ) for t in data["hourly"]["time"]]
    vals = [v or 0.0 for v in data["hourly"]["snowfall"]]
    hourly = {hour_key(t): v for t, v in zip(times, vals)}
    start = hour_key(now)
    past24 = sum(hourly.get(start - timedelta(hours=h), 0.0) for h in range(1, 25))
    return {"past24": past24, "hourly": hourly}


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
        area = resort.get(field) or {}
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
      hours:text(row,'Lift_timing__'), area:area(row)}));
  const trails = [...document.querySelectorAll('#trail-7 li[class*="TrailWidget_trail__"]')]
    .map(row => ({name:text(row,'TrailWidget_name__'), status:text(row,'TrailWidget_status__'),
      area:area(row), groomed:!!row.querySelector('.fa-grooming-light')}));
  return {lifts, trails,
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
                lifts.append(item)
            else:
                # Absence of the icon does not prove a trail was never groomed.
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
    for wrapper in feed.get("data", []):
        cc = wrapper.get("cc", wrapper) if isinstance(wrapper, dict) else None
        if not isinstance(cc, dict):
            continue
        location = cc.get("location") or {}
        route = _route_key(location.get("route"))
        if route not in records_by_route:
            continue
        county = str(location.get("county") or "").strip()
        if county and county not in ROAD_COUNTIES[route]:
            continue
        in_service = parse_bool(cc.get("inService"))
        if in_service is False:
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
        "method": "Worst active chain-control code in the nearby District 3 county segment for each route.",
    }


# ---------- Combining ----------
def window_sum(hourly: dict[datetime, float], start: datetime, hours: int) -> float:
    return sum(hourly.get(start + timedelta(hours=h), 0.0) for h in range(hours))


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
            source: round(window_sum(result[source]["hourly"], start, hours), 1) if source in result else None
            for source in SOURCES
        }
        windows[name] = {"inches": combine(per.values()), **per}

    daily = []
    for date_key in days:
        per = {
            source: round(per_day[source].get(date_key, 0.0), 1) if source in result else None
            for source in SOURCES
        }
        daily.append({"date": date_key, "inches": combine(per.values()), **per})

    return {
        "generated": datetime.now(UTC).isoformat(),
        "elevation_ft_open_meteo": round(CFG["elevation_m"] * 3.28084),
        "elevation_ft_nws": result.get("nws", {}).get("elevation_ft"),
        "past24": round(result["open_meteo"]["past24"], 1) if "open_meteo" in result else None,
        "windows": windows,
        "daily": daily,
        "snowbase": snowbase or {"readings": [], "updated": None},
        "operations": operations or {"lifts": [], "zones": [], "counts": {"lifts": 0, "trails": 0}},
        "roads": roads or {"routes": {}, "generated": None},
        "errors": errors,
    }


def main(out_path: str) -> None:
    result: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name, fn in (("open_meteo", open_meteo), ("nws", nws)):
        try:
            result[name] = fn()
        except Exception as exc:  # keep going if one source is down
            errors[name] = f"{type(exc).__name__}: {exc}"
            print(f"{name} failed: {errors[name]}", file=sys.stderr)

    snowbase = None
    try:
        snowbase = parse_snowbase(get_json(MTNPOWDER_URL))
    except Exception as exc:
        errors["snowbase"] = f"{type(exc).__name__}: {exc}"
        print(f"snowbase failed: {errors['snowbase']}", file=sys.stderr)

    operations, operation_errors = fetch_operations()
    errors.update(operation_errors)
    for name, message in operation_errors.items():
        print(f"{name} failed: {message}", file=sys.stderr)

    roads = None
    try:
        roads = parse_chain_controls(get_json(CALTRANS_CC_URL))
    except Exception as exc:
        errors["roads"] = f"{type(exc).__name__}: {exc}"
        print(f"roads failed: {errors['roads']}", file=sys.stderr)

    if not result and snowbase is None and not operations.get("lifts") and not operations.get("zones") and roads is None:
        sys.exit("All data sources failed; keeping the previous dashboard data.")

    out = build(result, errors, datetime.now(TZ), snowbase, operations, roads)
    destination = Path(out_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(out, indent=1))
    print(json.dumps({
        "generated": out["generated"],
        "forecast_sources": sorted(result),
        "snowbase": snowbase and [r["inches"] for r in snowbase["readings"]],
        "lifts": operations.get("counts", {}).get("lifts", 0),
        "trails": operations.get("counts", {}).get("trails", 0),
        "roads": list((roads or {}).get("routes", {})),
        "errors": sorted(errors),
    }))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data.json")
