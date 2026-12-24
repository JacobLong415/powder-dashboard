# Palisades Powder Dashboard — winter update
Static GitHub Pages dashboard, no alerts or accounts. Upload index.html, enhancements.js,
fetch_snow.py, config.json, README.md and the tests folder to the repository root;
replace .github/workflows/powder.yml with the workflow in this ZIP.
Do not place the ZIP itself or its contents inside a new nested folder.
Run the Powder dashboard workflow manually after committing, then open the usual Pages URL.

## Data and freshness
- The workflow targets every five minutes, collecting lifts/trails/grooming plus the
  Caltrans chain-control and active lane-closure feeds. Mountain weather is refreshed
  at approximately 15-minute intervals; snowfall forecast and depth approximately hourly;
  USDA daily station history approximately daily. GitHub scheduled runs may be delayed
  or skipped. Manual workflow dispatch forces all sections. Each successful collection is timestamped.
- Each run attempts to retrieve its previous published data.json so a temporary outage
  retains last successful data and displays a source issue. If unavailable, it starts
  with an empty snapshot. Stale clocks are warnings, not guarantees of current operation.
- Reload controls check the newest published JSON; a static public site cannot securely
  trigger GitHub Actions without authentication. Automatic reload checks every minute.
- Forecast uses Open-Meteo and NWS where complete forecast intervals exist; no missing
  snowfall hour is treated as zero. Today shows the remaining hours.
- Recent snowfall is explicitly modelled snowfall from Open-Meteo completed hourly
  values, not observed snow stake readings. Weather is modelled at 8,005 ft (configured
  elevation), not a peak sensor. Resort base depth remains separate; missing peak stays blank.
- Operations scrape the officially rendered Mountain Report from Palisades Tahoe using
  Playwright Chromium. Grooming and difficulty come from source icons. Zones are official;
  no lift-to-trail or resort-specific assignments are guessed. Favorites are saved locally
  to the user's browser.
- Powder score: 65 points fresh modelled snow up to 12 inches, 20 temperature points,
  15 wind-gust points; during typical operating hours a confirmed all-lifts-closed
  report forces a low score. This is a recreational index, not a safety or access forecast.
- Jerry score: illustrative crowd demand estimate using weekday/weekend, Dec 24–Jan 2
  holiday period, modelled snowfall and reported lift capacity during 9–4 PT if fresh.
  It is not actual crowd counts or live lift waits.
- Road corridor uses geographic bounds near Donner Summit–Truckee and Truckee–Tahoe City;
  exact named checkpoint fallback where coordinate data is missing. Active closure
  status requires reported start, no recorded end/cancellation. Only a full mainline/
  conventional highway closure elevates the chain-control severity to tier 5. Closures
  crossing the corridor without an endpoint inside may be missed. Consult Caltrans QuickMap.
- Webcam players are official Ozolio and Roundshot embeds copied from the resort's
  webcam page. Third-party player availability depends on browser/provider embedding policy.
- Season stats use USDA NRCS Palisades Tahoe SNOTEL station 784 daily snow depth in inches,
  October 1 onward. These are snowpack depth, not season snowfall.

## Testing
python -m unittest discover -s tests -v
node --check enhancements.js
Chromium integration tests require playwright and installed Chromium; CI checks on push/manual runs.
Source endpoints may be unavailable or change; no sample readings are shipped.
