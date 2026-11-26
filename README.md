# DDOT Next Bus

A small Python command-line app that shows upcoming scheduled and real-time
Detroit Department of Transportation (DDOT) arrivals for one bus stop.

## Setup

This project uses Python 3.15 and `uv`.

```powershell
uv sync
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

The example configuration selects DDOT stop number `358`. The local `.env` is
ignored by Git so settings stay on your machine. Edit `DDOT_STOP_NUMBER` in
`.env` to use another stop. The app looks up that value as the GTFS `stop_code`
first, then as a `stop_id`, and uses the matching internal stop ID to join
schedule and live data. If the static feed is not downloadable from your
network, set `DDOT_GTFS_ZIP_PATH` in `.env` to the path of a DDOT GTFS zip file.

## Run

Show one snapshot:

```powershell
uv run python main.py
```

Refresh continuously (Ctrl+C to stop):

```powershell
uv run python main.py --watch
```

You can choose how many departures to show with `--limit`:

```powershell
uv run python main.py --limit 3
```

`python main.py` also runs the app directly from a checkout. The static GTFS
archive is cached locally and refreshed after `DDOT_CACHE_TTL_HOURS` (default
24). Trip updates and service alerts are requested each time the display
refreshes. Scheduled times are still shown if live estimates are unavailable.

## Configuration

See `.env.example` for the available settings:

| Setting | Default | Purpose |
| --- | --- | --- |
| `DDOT_STOP_NUMBER` | `358` | Customer-facing stop code (falls back to `stop_id`) |
| `DDOT_STATIC_GTFS_URL` | DDOT GTFS archive | Static routes, stops, and schedule |
| `DDOT_TRIP_UPDATES_URL` | DDOT trips endpoint | Live arrival estimates (GTFS Realtime protobuf) |
| `DDOT_ALERTS_URL` | DDOT alerts endpoint | Active route/stop notices |
| `DDOT_REFRESH_SECONDS` | `30` | Refresh delay used with `--watch` |
| `DDOT_MAX_ARRIVALS` | `5` | Default number of departures |
| `DDOT_CACHE_TTL_HOURS` | `24` | How long to keep a downloaded schedule before refreshing |
| `DDOT_GTFS_ZIP_PATH` | unset | Optional local GTFS zip path |

## Tests

```powershell
uv run python -m unittest discover -v
```
