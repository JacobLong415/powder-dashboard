#!/usr/bin/env python3
"""Fetch snowfall for Palisades Tahoe from Open-Meteo and the National Weather Service,
blend them into one number, and write a small data.json for the dashboard.

Usage: python fetch_snow.py site/data.json
"""
import json
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

CFG = json.loads((Path(__file__).parent / "config.json").read_text())
TZ = ZoneInfo(CFG["timezone"])
UTC = timezone.utc
UA = "PalisadesPowderDashboard/1.0 (personal project)"
DAYS_AHEAD = 7
WINDOWS = {"next24": 24, "next72": 72, "next120": 120}  # hours: 24 hours, 3 days, 5 days
SOURCES = ("open_meteo", "nws")


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def hour_key(dt):
    """Normalize any datetime to the start of its hour, in UTC."""
    return dt.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


# ---------- Open-Meteo ----------
def open_meteo():
    params = {
        "latitude": CFG["latitude"], "longitude": CFG["longitude"],
        "elevation": CFG["elevation_m"], "hourly": "snowfall",
        "precipitation_unit": "inch", "timezone": CFG["timezone"],
        "past_days": 2, "forecast_days": DAYS_AHEAD + 1,
    }
    data = get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params))
    return parse_open_meteo(data, datetime.now(TZ))


def parse_open_meteo(data, now):
    times = [datetime.fromisoformat(t).replace(tzinfo=TZ) for t in data["hourly"]["time"]]
    vals = [v or 0.0 for v in data["hourly"]["snowfall"]]
    hourly = {hour_key(t): v for t, v in zip(times, vals)}
    start = hour_key(now)
    past24 = sum(hourly.get(start - timedelta(hours=h), 0.0) for h in range(1, 25))
    return {"past24": past24, "hourly": hourly}


# ---------- National Weather Service ----------
def parse_duration_hours(text):
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", text)
    if not m:
        return 1
    d, h, mi = (int(x) if x else 0 for x in m.groups())
    return max(1, d * 24 + h + (1 if mi else 0))


def parse_nws_grid(grid):
    """snowfallAmount values are in mm over multi-hour periods; spread them across the hours."""
    prop = grid["properties"]["snowfallAmount"]
    unit = prop.get("uom", "wmoUnit:mm")
    hourly = {}
    for item in prop["values"]:
        if item.get("value") is None:
            continue
        start_s, dur_s = item["validTime"].split("/")
        start = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
        hours = parse_duration_hours(dur_s)
        mm = item["value"] if unit.endswith("mm") else item["value"] * 25.4
        per_hour = mm / 25.4 / hours
        for h in range(hours):
            k = hour_key(start + timedelta(hours=h))
            hourly[k] = hourly.get(k, 0.0) + per_hour
    elev_m = (grid["properties"].get("elevation") or {}).get("value")
    return {"hourly": hourly, "elevation_ft": round(elev_m * 3.28084) if elev_m else None}


def nws():
    pt = get_json(f"https://api.weather.gov/points/{CFG['latitude']},{CFG['longitude']}")
    grid = get_json(pt["properties"]["forecastGridData"])
    return parse_nws_grid(grid)


# ---------- Combining ----------
def window_sum(hourly, start, hours):
    return sum(hourly.get(start + timedelta(hours=h), 0.0) for h in range(hours))


def daily_sums(hourly):
    bins = {}
    for k, v in hourly.items():
        d = k.astimezone(TZ).date().isoformat()
        bins[d] = bins.get(d, 0.0) + v
    return bins


def combine(values):
    """One number: the average of whichever sources have data."""
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


def build(result, errors, now):
    start = hour_key(now)
    today = now.date()
    days = [(today + timedelta(days=i)).isoformat() for i in range(DAYS_AHEAD + 1)]
    per_day = {s: daily_sums(result[s]["hourly"]) for s in result}

    windows = {}
    for name, hours in WINDOWS.items():
        per = {s: round(window_sum(result[s]["hourly"], start, hours), 1) if s in result else None for s in SOURCES}
        windows[name] = {"inches": combine(per.values()), **per}

    daily = []
    for d in days:
        per = {s: round(per_day[s].get(d, 0.0), 1) if s in result else None for s in SOURCES}
        daily.append({"date": d, "inches": combine(per.values()), **per})

    return {
        "generated": datetime.now(UTC).isoformat(),
        "elevation_ft_open_meteo": round(CFG["elevation_m"] * 3.28084),
        "elevation_ft_nws": result.get("nws", {}).get("elevation_ft"),
        "past24": round(result["open_meteo"]["past24"], 1) if "open_meteo" in result else None,
        "windows": windows,
        "daily": daily,
        "errors": errors,
    }


def main(out_path):
    result, errors = {}, {}
    for name, fn in (("open_meteo", open_meteo), ("nws", nws)):
        try:
            result[name] = fn()
        except Exception as e:  # keep going if one source is down
            errors[name] = f"{type(e).__name__}: {e}"
            print(f"{name} failed: {errors[name]}", file=sys.stderr)
    if not result:
        sys.exit("Both sources failed; keeping the previous dashboard data.")
    out = build(result, errors, datetime.now(TZ))
    Path(out_path).write_text(json.dumps(out, indent=1))
    print(json.dumps(out)[:700])


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data.json")
