# Risk-First Market Confirmation Dashboard

## Local use

Install dependencies and run:

```powershell
pip install -r requirements.txt
python main.py
```

Open the printed local URL (normally `http://127.0.0.1:5000`). The responsive PWA can be installed from Safari on iOS using **Add to Home Screen**, or from Chrome on Android using **Install app**. Live API data is never served from the offline cache.

To run the legacy terminal-only cockpit instead, use `python main.py --cli`.

## Data sources and refresh

- Yahoo Finance via `yfinance` provides DXY, EUR/USD, USD/JPY, Gold, US10Y, VIX, candles, and a volume/VWAP proxy. Market candles refresh about every 30 seconds; the dashboard polls about every 5 seconds.
- The Forex Factory public weekly JSON feed provides upcoming and past USD calendar events. The server syncs it every 30 minutes and preserves the local cache on the persistent data directory.
- BLS, FXStreet, and MUFG links are research references only; the app does not scrape or ingest their articles.
- The dashboard displays feed providers and last-update times. The user does not need to manually update upcoming events.
- Data-provider requests require no API keys. Paper write APIs are disabled unless `DASHBOARD_ACCESS_KEY` is explicitly configured. There is no broker connection or live-order UI.

## Cloud access when the PC is off

The repository includes `Dockerfile`, `render.yaml`, `wsgi.py`, and `requirements.txt` for a Render Blueprint deployment with a persistent disk. To publish it, push this repository to a Git provider, create a Render account, and deploy the Blueprint from the repository. Render supplies a permanent HTTPS URL that works on desktop and mobile while the service is running; the configured persistent disk keeps the calendar cache and paper state across restarts. The Blueprint uses a paid Starter service and a 1 GB disk.

Cloud deployment cannot be completed from this workspace: it needs the user's Git-provider and hosting accounts. After the one-time deploy, calendar and market refreshes run automatically on the server. `DASHBOARD_ACCESS_KEY` is optional and should remain unset for read-only access.

## Safety and limitations

- The confirmation panel distinguishes directional bias from confirmation. It requires aligned 1H/4H DXY and at least two of EUR/USD, Gold, and US yield daily checks; a missing high-impact release actual is shown as waiting, not guessed.
- Yahoo volume is a proxy, not consolidated FX market volume. Prices and candles can be delayed and are not executable broker quotes.
- The underlying risk engine and persistent paper monitor remain in the server, but the dashboard intentionally has no trade-entry form. Paper write APIs are disabled unless an access key is explicitly configured.
- This is not a validated profitable strategy or a live execution system. A public cloud dashboard exposes read-only market information; configure hosting access controls if the data view should be private.

