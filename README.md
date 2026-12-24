# Palisades Powder Dashboard

A static, GitHub Pages dashboard for Palisades Tahoe snowfall forecasts, resort-reported snow depth, lift operations, trail/grooming information when available, and nearby Caltrans chain controls.

The dashboard is view-only: alert thresholds, browser notifications, and reminder logic have been removed.

## What it displays

- **Snow forecast:** 24-hour, 3-day, and 5-day snowfall estimates plus a seven-day bar chart. Daily bars are scaled to forecast inches.
- **Mountain snowbase:** lower mountain (about 6,200 ft), upper mountain (about 8,000 ft), and the resort's Siberia Crest / peak sensor (about 8,700 ft). Missing readings remain unavailable; they are never filled with zero or an estimate.
- **Lift operations:** lift-by-lift status from Liftie for both Palisades / Olympic Valley and Alpine Meadows, with the required attribution shown in the page.
- **Trails and grooming:** the collector checks the official Palisades Mountain Report for its trail-detail payload. The report organizes trails by mountain zone; the dashboard does not invent a lift-to-trail mapping. If the live detail payload cannot be read, this section explicitly reports that the data is unavailable.
- **Road danger:** a conservative I-80 and SR-89 indicator based on active Caltrans District 3 chain-control records in nearby counties. It is not a complete safety forecast and does not include every crash, closure, traffic delay, or changing weather condition.

## Data sources

| Data | Source | Notes |
|---|---|---|
| Snowfall forecast | [Open-Meteo](https://open-meteo.com/) and [National Weather Service](https://www.weather.gov/documentation/services-web-api) | Available sources are blended; missing sources are omitted rather than treated as zero. |
| Snow depth | [MtnPowder feed](https://mtnpowder.com/feed/) | Palisades lower / mid-mountain / Siberia Crest readings. A missing summit reading is shown as unavailable. |
| Lift status | [Liftie](https://liftie.info/) | Attribution: “Lift status provided by Liftie.” Its API is documented at `https://liftie.info/api/resort/palisades` and `https://liftie.info/api/resort/alpine`. |
| Trail status and grooming | [Palisades Tahoe Mountain Report](https://www.palisadestahoe.com/mountain-information/mountain-report) | Trail data is grouped by official mountain zone. The site may render detail data client-side; if the page source does not expose it, the dashboard says unavailable. |
| Road chain controls | [Caltrans District 3 feed](https://cwwp2.dot.ca.gov/data/d3/cc/ccStatusD03.json) | Uses active chain-control records for nearby counties along I-80 and SR-89. No matching record means unverified, not safe/perfect. |

## Update cadence

`.github/workflows/powder.yml` collects source data hourly and deploys the static site to GitHub Pages. The page reloads its latest generated `data.json` every ten minutes and has a manual **Reload latest snapshot** button; this reloads the most recent snapshot and does not trigger a new GitHub Actions run.

## Run locally

Requires Python 3.10+ (the workflow uses Python 3.12).

```bash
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
