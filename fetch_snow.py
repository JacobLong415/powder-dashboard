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
from html.parser import HTMLParser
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
LIFTIE_URL = "https://liftie.info/api/resort/{resort}"
LIFTIE_RESORTS = (("palisades", "Palisades"), ("alpine", "Alpine Meadows"))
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


def get_text(url: str) -> str:
    req = Request(
        url,
        headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*"},
    )
    with urlopen(req, timeout=35) as resp:
        return resp.read().decode(resp.headers.get_content_charset() or "utf-8", "replace")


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


# ---------- Liftie lift status ----------
def status_text(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("label", "name", "status", "description", "text", "state"):
            if value.get(key) is not None:
                return status_text(value[key])
        return "Unknown"
    if isinstance(value, bool):
        return "Open" if value else "Closed"
    return str(value).strip() if value is not None else "Unknown"


def normalise_lift(item: Any, area: str | None = None) -> dict[str, Any] | None:
    if isinstance(item, str):
        return {"name": item, "status": "Unknown", "area": area}
    if not isinstance(item, dict):
        return None
    name = item.get("name") or item.get("Name") or item.get("title") or item.get("liftName")
    if not name:
        return None
    status = item.get("status") or item.get("Status") or item.get("state") or item.get("statusText")
    if status is None and "open" in item:
        status = "Open" if parse_bool(item.get("open")) else "Closed"
    elif status is None and "isOpen" in item:
        status = "Open" if parse_bool(item.get("isOpen")) else "Closed"
    return {
        "name": str(name).strip(),
        "status": status_text(status),
        "area": item.get("area") or item.get("Area") or item.get("group") or item.get("MountainAreaName") or area,
        "hours": item.get("hours") or item.get("Hours") or item.get("schedule"),
    }


def find_named_arrays(payload: Any, keys: set[str], found: list[tuple[str | None, list[Any]]], area: str | None = None) -> None:
    if isinstance(payload, dict):
        local_area = payload.get("MountainAreaName") or payload.get("areaName") or payload.get("AreaName") or payload.get("zone") or area
        # A mountain-area object often uses Name as the section heading.
        if not local_area and any(str(k).lower() in {"trails", "runs", "lifts"} for k in payload):
            local_area = payload.get("Name") or payload.get("name")
        for key, value in payload.items():
            key_lower = key.lower()
            if key_lower in keys and isinstance(value, list):
                found.append((str(local_area) if local_area else None, value))
            elif key_lower in {"mountainareas", "mountain_areas", "areas", "zones"} and isinstance(value, list):
                for section in value:
                    section_name = None
                    if isinstance(section, dict):
                        section_name = section.get("Name") or section.get("name") or section.get("MountainAreaName")
                    find_named_arrays(section, keys, found, str(section_name or local_area or area) if (section_name or local_area or area) else None)
            else:
                find_named_arrays(value, keys, found, str(local_area) if local_area else area)
    elif isinstance(payload, list):
        for item in payload:
            find_named_arrays(item, keys, found, area)


def parse_liftie(payload: Any, default_area: str | None = None) -> list[dict[str, Any]]:
    """Parse Liftie's resort payload, whose lift statuses are keyed by lift name."""
    lifts: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(item: Any, area: str | None = None) -> None:
        lift = normalise_lift(item, area)
        if not lift:
            return
        key = lift["name"].casefold()
        if key not in seen:
            seen.add(key)
            lifts.append(lift)

    # Liftie's API exposes data.lifts.status as {"Lift name": "open"} and
    # data.lifts.stats as a separate aggregate. Do not mistake stats for lifts.
    def collect_status_maps(node: Any) -> None:
        if isinstance(node, dict):
            lift_block = node.get("lifts")
            if isinstance(lift_block, dict):
                status_map = lift_block.get("status")
                if isinstance(status_map, dict):
                    for name, status in status_map.items():
                        add({"name": name, "status": status, "area": default_area})
            for value in node.values():
                if isinstance(value, (dict, list)):
                    collect_status_maps(value)
        elif isinstance(node, list):
            for value in node:
                collect_status_maps(value)

    collect_status_maps(payload)

    # Keep compatibility with list-shaped alternatives and official report payloads.
    found: list[tuple[str | None, list[Any]]] = []
    find_named_arrays(payload, {"lifts", "liftlist", "liftstatus"}, found)
    for area, items in found:
        for item in items:
            add(item, area or default_area)

    if default_area:
        for lift in lifts:
            lift["area"] = lift.get("area") or default_area

    return sorted(lifts, key=lambda x: (str(x.get("area") or ""), x["name"].casefold()))


# ---------- Official report trail/lift data (embedded JSON when available) ----------
class ScriptCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_script = False
        self.current: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.in_script = True
            self.current = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self.in_script:
            self.scripts.append("".join(self.current))
            self.current = []
            self.in_script = False

    def handle_data(self, data: str) -> None:
        if self.in_script:
            self.current.append(data)


def find_embedded_json(html: str) -> list[Any]:
    collector = ScriptCollector()
    collector.feed(html)
    payloads: list[Any] = []
    decoder = json.JSONDecoder()
    for script in collector.scripts:
        text = script.strip()
        if not text:
            continue
        starts = [0] if text.startswith(("{", "[")) else []
        # Sitecore/SPA pages sometimes wrap serialized state in a JS assignment.
        match = re.search(r"(?:=|\()\s*([\[{])", text)
        if match:
            starts.append(match.start(1))
        for start in dict.fromkeys(starts):
            try:
                value, _ = decoder.raw_decode(text[start:])
            except json.JSONDecodeError:
                continue
            if isinstance(value, (dict, list)):
                payloads.append(value)
    return payloads


def normalise_trail(item: Any, area: str | None = None) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        if isinstance(item, str):
            return {"name": item, "status": "Unknown", "grooming": "Unknown", "area": area}
        return None
    name = item.get("Name") or item.get("name") or item.get("TrailName") or item.get("title")
    if not name:
        return None
    status = item.get("StatusEnglish") or item.get("Status") or item.get("status") or item.get("statusText")
    if status is None and ("IsOpen" in item or "isOpen" in item):
        status = "Open" if parse_bool(item.get("IsOpen", item.get("isOpen"))) else "Closed"
    grooming_raw = item.get("GroomingStatus") or item.get("groomingStatus") or item.get("Grooming") or item.get("grooming")
    if isinstance(grooming_raw, dict):
        grooming_raw = grooming_raw.get("label") or grooming_raw.get("status") or grooming_raw.get("name")
    grooming = "Unknown"
    if parse_bool(grooming_raw) is True or str(grooming_raw).strip().lower() in {"groomed", "grooming", "overnight groom"}:
        grooming = "Groomed" if str(grooming_raw).strip().lower() != "overnight groom" else "Overnight groom"
    elif parse_bool(grooming_raw) is False:
        grooming = "Not groomed"
    elif grooming_raw not in (None, "", "--", "Unknown"):
        grooming = str(grooming_raw).strip()
    return {
        "name": str(name).strip(),
        "status": status_text(status),
        "grooming": grooming,
        "area": item.get("MountainAreaName") or item.get("area") or item.get("Area") or area,
        "difficulty": item.get("Difficulty") or item.get("difficulty"),
        "snowmaking": item.get("SnowMaking") or item.get("snowmaking"),
    }


def parse_official_report_payloads(payloads: list[Any]) -> dict[str, Any]:
    trail_arrays: list[tuple[str | None, list[Any]]] = []
    lift_arrays: list[tuple[str | None, list[Any]]] = []
    for payload in payloads:
        find_named_arrays(payload, {"trails", "runs", "traillist", "trailstatus"}, trail_arrays)
        find_named_arrays(payload, {"lifts", "liftlist", "liftstatus"}, lift_arrays)
    zones: dict[str, list[dict[str, Any]]] = {}
    seen_trails: set[str] = set()
    for area, items in trail_arrays:
        area_name = area or "Mountain area not specified"
        for item in items:
            trail = normalise_trail(item, area_name)
            if not trail:
                continue
            key = trail["name"].casefold()
            if key in seen_trails:
                continue
            seen_trails.add(key)
            zones.setdefault(str(trail.get("area") or area_name), []).append(trail)
    lifts: list[dict[str, Any]] = []
    seen_lifts: set[str] = set()
    for area, items in lift_arrays:
        for item in items:
            lift = normalise_lift(item, area)
            if not lift:
                continue
            key = lift["name"].casefold()
            if key not in seen_lifts:
                seen_lifts.add(key)
                lifts.append(lift)
    zone_list = [
        {"name": name, "trails": sorted(trails, key=lambda x: x["name"].casefold())}
        for name, trails in sorted(zones.items(), key=lambda x: x[0].casefold())
    ]
    return {"zones": zone_list, "lifts": lifts}


def fetch_operations() -> tuple[dict[str, Any], dict[str, str]]:
    errors: dict[str, str] = {}
    lifts: list[dict[str, Any]] = []
    zones: list[dict[str, Any]] = []
    lift_source = "Liftie"
    trail_source = "Palisades Tahoe Mountain Report"

    # Palisades Tahoe's two lift networks are separate entries in Liftie.
    for resort_key, area_name in LIFTIE_RESORTS:
        try:
            resort_lifts = parse_liftie(get_json(LIFTIE_URL.format(resort=resort_key)), area_name)
            if not resort_lifts:
                errors[f"lift_status_{resort_key}"] = "Liftie responded, but its lift list could not be recognised."
            lifts.extend(resort_lifts)
        except Exception as exc:
            errors[f"lift_status_{resort_key}"] = f"{type(exc).__name__}: {exc}"

    liftie_was_used = bool(lifts)

    # Deduplicate by name after collecting both areas. Official report data is
    # merged where available rather than replacing one of the two lift networks.
    try:
        html = get_text(MOUNTAIN_REPORT_URL)
        parsed = parse_official_report_payloads(find_embedded_json(html))
        zones = parsed["zones"]
        if parsed["lifts"]:
            by_name = {lift["name"].casefold(): lift for lift in lifts}
            for official_lift in parsed["lifts"]:
                by_name[official_lift["name"].casefold()] = official_lift
            lifts = sorted(by_name.values(), key=lambda x: (str(x.get("area") or ""), x["name"].casefold()))
            lift_source = "Palisades Tahoe Mountain Report + Liftie"
        if not zones:
            errors["trail_status"] = "The official Mountain Report did not expose a readable trail-detail payload in its page source."
    except Exception as exc:
        errors["trail_status"] = f"{type(exc).__name__}: {exc}"

    used_liftie = liftie_was_used
    return {
        "lifts": lifts,
        "zones": zones,
        "counts": {
            "lifts": len(lifts),
            "trails": sum(len(zone["trails"]) for zone in zones),
        },
        "lift_source": lift_source if lifts else None,
        "trail_source": trail_source if zones else None,
        "lift_source_url": LIFTIE_URL.format(resort="palisades") if used_liftie else MOUNTAIN_REPORT_URL,
        "trail_source_url": MOUNTAIN_REPORT_URL,
        "liftie_attribution": "Lift status provided by Liftie" if used_liftie else None,
    }, errors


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
