#!/usr/bin/env python3
"""Fetch snowfall for Palisades Tahoe from Open-Meteo and the National Weather Service,
and write a small data.json for the dashboard.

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
UA = "PalisadesPowderDashboard/1.0 (personal project)"
DAYS_AHEAD = 7


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def add_hour(bins, when, inches):
    """Add snowfall to the local calendar day containing `when`."""
    key = when.astimezone(TZ).date().isoformat()
    bins[key] = bins.get(key, 0.0) + inches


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
    bins = {}
    for t, v in zip(times, vals):
        add_hour(bins, t, v)
    hour_start = now.replace(minute=0, second=0, microsecond=0)
    idx = next(i for i, t in enumerate(times) if t == hour_start)
    past24 = sum(vals[max(0, idx - 24):idx])
    return {"past24": past24, "daily": bins}


# ---------- National Weather Service ----------
def parse_duration_hours(text):
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", text)
    if not m:
        return 1
    d, h, mi = (int(x) if x else 0 for x in m.groups())
    return max(1, d * 24 + h + (1 if mi else 0))


def parse_nws_grid(grid):
    """snowfallAmount values are in mm over multi-hour periods; spread them across hours."""
    prop = grid["properties"]["snowfallAmount"]
    unit = prop.get("uom", "wmoUnit:mm")
    bins = {}
    for item in prop["values"]:
        if item.get("value") is None:
            continue
        start_s, dur_s = item["validTime"].split("/")
        start = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
        hours = parse_duration_hours(dur_s)
        mm = item["value"] if unit.endswith("mm") else item["value"] * 25.4  # assume inches otherwise
        per_hour = mm / 25.4 / hours
        for h in range(hours):
            add_hour(bins, start + timedelta(hours=h), per_hour)
    elev_m = (grid["properties"].get("elevation") or {}).get("value")
    return {"daily": bins, "elevation_ft": round(elev_m * 3.28084) if elev_m else None}


def nws():
    pt = get_json(f"https://api.weather.gov/points/{CFG['latitude']},{CFG['longitude']}")
    grid = get_json(pt["properties"]["forecastGridData"])
    return parse_nws_grid(grid)


def main(out_path):
    now = datetime.now(TZ)
    today = now.date()
    days = [(today + timedelta(days=i)).isoformat() for i in range(DAYS_AHEAD + 1)]
    result, errors = {}, {}
    for name, fn in (("open_meteo", open_meteo), ("nws", nws)):
        try:
            result[name] = fn()
        except Exception as e:  # keep going if one source is down
            errors[name] = f"{type(e).__name__}: {e}"
            print(f"{name} failed: {errors[name]}", file=sys.stderr)
    if len(result) == 0:
        sys.exit("Both sources failed; keeping the previous dashboard data.")

    def day_val(src, d):
        if src not in result:
            return None
        v = result[src]["daily"].get(d)
        return round(v, 1) if v is not None else 0.0

    out = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "elevation_ft_open_meteo": round(CFG["elevation_m"] * 3.28084),
        "elevation_ft_nws": result.get("nws", {}).get("elevation_ft"),
        "past24_open_meteo": round(result["open_meteo"]["past24"], 1) if "open_meteo" in result else None,
        "daily": [{"date": d, "open_meteo": day_val("open_meteo", d), "nws": day_val("nws", d)} for d in days],
        "errors": errors,
    }
    Path(out_path).write_text(json.dumps(out, indent=1))
    print(json.dumps(out)[:600])


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data.json")
