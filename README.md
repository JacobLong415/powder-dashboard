# Palisades Powder Dashboard

A static, GitHub Pages dashboard for Palisades Tahoe snowfall forecasts, resort-reported snow depth, lift operations, trail/grooming information when available, and nearby Caltrans chain controls.

The dashboard is view-only: alert thresholds, browser notifications, and reminder logic have been removed.

## What it displays

- **Snow forecast:** 24-hour, 3-day, and 5-day snowfall estimates plus a seven-day bar chart. Daily bars are scaled to forecast inches.
- **Mountain snowbase:** lower mountain (about 6,200 ft), upper mountain (about 8,000 ft), and the resort's Siberia Crest / peak sensor (about 8,700 ft). The resort is the primary source. A recent measured USDA SNOTEL reading from station 784 (8,010 ft) is an upper-mountain fallback only; the card labels its actual elevation, source and date. Missing readings remain unavailable; they are never filled with zero or an estimate.
- **Lift operations:** lift-by-lift status from the official Palisades Tahoe Mountain Report, covering both Olympic Valley and Alpine Meadows.
- **Trails and grooming:** the collector renders the official report using Chromium and extracts its trail rows and grooming icons. Trails are grouped by resort-defined zones. No grooming mark means the icon is absent; it does not guarantee ungroomed terrain.
- **Road danger:** a conservative I-80 and SR-89 indicator based on active Caltrans District 3 chain-control records in nearby counties. It is not a complete safety forecast and does not include every crash, closure, traffic delay, or changing weather condition.

## Data sources

| Data | Source | Notes |
|---|---|---|
| Snowfall forecast | [Open-Meteo](https://open-meteo.com/) and [National Weather Service](https://www.weather.gov/documentation/services-web-api) | Available sources are blended; missing sources are omitted rather than treated as zero. |
| Snow depth | [MtnPowder feed](https://mtnpowder.com/feed/) and [USDA NRCS SNOTEL station 784](https://wcc.sc.egov.usda.gov/nwcc/site?sitenum=784&state=ca) | Resort readings are nested inside SnowReport. Upper-mountain fallback is the latest valid daily SNWD measurement in inches, at most two calendar days old. Summit remains unreported if no measured value is provided. |
| Lift status | [Palisades Mountain Report](https://www.palisadestahoe.com/mountain-information/mountain-report) | Public MtnFeed widget rendered by Chromium. |
| Trail status and grooming | [Palisades Tahoe Mountain Report](https://www.palisadestahoe.com/mountain-information/mountain-report) | Extracts rendered run status and grooming indicators by official zone. If the widget fails, this section reports unavailable. |
| Road chain controls | [Caltrans District 3 feed](https://cwwp2.dot.ca.gov/data/d3/cc/ccStatusD03.json) | Uses active chain-control records for nearby counties along I-80 and SR-89. No matching record means unverified, not safe/perfect. |

## Mountain report integration

The resort page embeds the public MtnFeed widget (configured at `https://v4.mtnfeed.com/` with resort path `palisades-tahoe`). The widget creates the lift and trail lists through JavaScript. No stable documented raw JSON endpoint was verified, so the collector uses the actual rendered report instead of guessing an API URL. Its parser retains official zone labels, status text, operating hours and grooming markings; it never constructs lift-to-trail associations.

The live page was inspected on December 24, 2026. The same DOM selectors returned 39 lift rows and 301 trail rows without missing names, statuses or zones. The resort's displayed aggregate trail count was 296, so the dashboard labels the actual number of rows collected rather than claiming it is an official aggregate.

The browser setup and a fixture-based browser test are in the workflow. If setup or the official page fails, the other data continues to deploy. The first live GitHub Actions run is needed to verify that the resort accepts requests from the GitHub runner.

## Update cadence

`.github/workflows/powder.yml` installs Chromium, tests the collector, collects source data hourly and deploys the static site to GitHub Pages. The page reloads its latest generated `data.json` every ten minutes and has a manual **Reload latest snapshot** button; this reloads the most recent snapshot and does not trigger a new GitHub Actions run.

## Run locally

Requires Python 3.10+ (the workflow uses Python 3.12).

```bash
python -m pip install playwright
python -m playwright install chromium
python fetch_snow.py data.json
python -m http.server 8000
```

Then open `http://localhost:8000/`.

All external data sources are optional. If a source fails, the collector records the failure under `errors` in `data.json` and keeps other sections working. If every source fails, it exits without replacing the existing output file.

## Tests

```bash
python -m unittest discover -s tests -v
python -m py_compile fetch_snow.py
```

## Road indicator interpretation

The road meter reflects the most severe active chain-control code found for each route in the selected nearby county set. The labels are presentation-only severity names:

1. Smooth Sailing — R-0
2. Snow Globe — snow watch / modified R-1
3. Chain Reaction — R-1
4. White-Knuckle Rodeo — R-2 or significant truck / chain restrictions
5. ABORT MISSION — R-3, road closure, traffic hold, or escort-level restriction

No current matching record is displayed as **Conditions Unverified**, not level 1. Always check [Caltrans QuickMap](https://quickmap.dot.ca.gov/) before driving.
