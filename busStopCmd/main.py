"""Show upcoming scheduled and real-time DDOT bus arrivals in the terminal."""

from __future__ import annotations

import argparse
import io
import os
import time
import zipfile
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from dotenv import load_dotenv
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2
from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text


PROJECT_ROOT = Path(__file__).resolve().parent
DETROIT_TZ = ZoneInfo("America/Detroit")
REQUEST_TIMEOUT = 25


class AppError(RuntimeError):
    """An expected configuration, schedule, or feed error."""


@dataclass(frozen=True)
class Settings:
    stop_number: str
    static_gtfs_url: str
    trip_updates_url: str
    alerts_url: str
    refresh_seconds: int
    max_arrivals: int
    cache_ttl_hours: int
    cache_dir: Path
    local_gtfs_zip: Path | None


@dataclass(frozen=True)
class Stop:
    stop_id: str
    stop_code: str
    name: str
    description: str


@dataclass(frozen=True)
class Departure:
    route: str
    destination: str
    stop_id: str
    trip_id: str
    stop_sequence: int
    service_date: date
    scheduled_at: datetime
    live_at: datetime | None = None
    delay_seconds: int | None = None


@dataclass
class GTFSData:
    stops: pd.DataFrame
    stop_times: pd.DataFrame
    trips: pd.DataFrame
    routes: pd.DataFrame
    calendar: pd.DataFrame
    calendar_dates: pd.DataFrame


@dataclass(frozen=True)
class StopPrediction:
    time: datetime | None
    delay_seconds: int | None
    skipped: bool = False


@dataclass
class TripUpdates:
    updates: dict[tuple[str, str, int | None, str], StopPrediction]
    canceled: set[tuple[str, str]]
    feed_timestamp: datetime | None


TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "stops.txt": (
        "stop_id", "stop_code", "stop_name", "stop_desc", "location_type", "parent_station"
    ),
    "stop_times.txt": (
        "trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type"
    ),
    "trips.txt": ("route_id", "service_id", "trip_id", "trip_headsign", "direction_id"),
    "routes.txt": (
        "route_id", "route_short_name", "route_long_name", "route_color", "route_text_color"
    ),
    "calendar.txt": (
        "service_id", "monday", "tuesday", "wednesday", "thursday", "friday",
        "saturday", "sunday", "start_date", "end_date"
    ),
    "calendar_dates.txt": ("service_id", "date", "exception_type"),
}


def _positive_int(name: str, default: int) -> int:
    value = os.getenv(name, str(default)).strip()
    try:
        number = int(value)
    except ValueError as exc:
        raise AppError(f"{name} must be a whole number; got {value!r}.") from exc
    if number < 1:
        raise AppError(f"{name} must be at least 1; got {number}.")
    return number


def _default_cache_dir() -> Path:
    if os.getenv("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "detroitbusstopcmd" / "cache"
    return Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")) / "detroitbusstopcmd"


def load_settings() -> Settings:
    """Load .env values, allowing explicit shell environment variables to win."""
    load_dotenv(PROJECT_ROOT / ".env")
    stop_number = os.getenv("DDOT_STOP_NUMBER", "358").strip()
    if not stop_number:
        raise AppError("DDOT_STOP_NUMBER cannot be empty.")

    local_zip = os.getenv("DDOT_GTFS_ZIP_PATH", "").strip()
    return Settings(
        stop_number=stop_number,
        static_gtfs_url=os.getenv(
            "DDOT_STATIC_GTFS_URL",
            "https://www.detroitmi.gov/Portals/0/docs/deptoftransportation/pdfs/ddot_gtfs.zip",
        ).strip(),
        trip_updates_url=os.getenv(
            "DDOT_TRIP_UPDATES_URL", "https://www.myddotbus.com/gtfsrt/trips"
        ).strip(),
        alerts_url=os.getenv(
            "DDOT_ALERTS_URL", "https://www.myddotbus.com/gtfsrt/alerts"
        ).strip(),
        refresh_seconds=_positive_int("DDOT_REFRESH_SECONDS", 30),
        max_arrivals=_positive_int("DDOT_MAX_ARRIVALS", 5),
        cache_ttl_hours=_positive_int("DDOT_CACHE_TTL_HOURS", 24),
        cache_dir=Path(os.getenv("DDOT_CACHE_DIR", str(_default_cache_dir()))).expanduser(),
        local_gtfs_zip=Path(local_zip).expanduser() if local_zip else None,
    )


def _read_static_archive(settings: Settings) -> zipfile.ZipFile:
    if settings.local_gtfs_zip is not None:
        if not settings.local_gtfs_zip.is_file():
            raise AppError(f"GTFS zip not found: {settings.local_gtfs_zip}")
        try:
            return zipfile.ZipFile(settings.local_gtfs_zip)
        except (OSError, zipfile.BadZipFile) as exc:
            raise AppError(f"Could not open GTFS zip {settings.local_gtfs_zip}: {exc}") from exc

    cache_path = settings.cache_dir / "ddot_gtfs.zip"
    if cache_path.is_file():
        age_seconds = datetime.now().timestamp() - cache_path.stat().st_mtime
        if age_seconds < settings.cache_ttl_hours * 3600:
            try:
                return zipfile.ZipFile(cache_path)
            except (OSError, zipfile.BadZipFile):
                cache_path.unlink(missing_ok=True)

    try:
        response = requests.get(
            settings.static_gtfs_url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; DDOTNext/0.1)"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        if cache_path.is_file():
            try:
                return zipfile.ZipFile(cache_path)
            except (OSError, zipfile.BadZipFile):
                cache_path.unlink(missing_ok=True)
        raise AppError(
            "Could not download DDOT's static GTFS schedule. Check the connection or set "
            "DDOT_GTFS_ZIP_PATH to a local GTFS zip in .env. "
            f"Source error: {exc}"
        ) from exc

    payload = response.content
    if not zipfile.is_zipfile(io.BytesIO(payload)):
        raise AppError(
            "DDOT's static GTFS URL did not return a zip archive. The URL may have changed; "
            "set DDOT_GTFS_ZIP_PATH to a local GTFS zip if needed."
        )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_path.with_suffix(".zip.tmp")
    temporary.write_bytes(payload)
    os.replace(temporary, cache_path)
    return zipfile.ZipFile(io.BytesIO(payload))


def _read_gtfs_table(archive: zipfile.ZipFile, filename: str) -> pd.DataFrame:
    if filename not in archive.namelist():
        return pd.DataFrame(columns=TABLE_COLUMNS[filename])
    try:
        return pd.read_csv(
            io.BytesIO(archive.read(filename)),
            dtype=str,
            keep_default_na=False,
            usecols=lambda column: column in TABLE_COLUMNS[filename],
        )
    except (OSError, ValueError, KeyError, pd.errors.ParserError) as exc:
        raise AppError(f"Could not read {filename} from the GTFS archive: {exc}") from exc


def load_gtfs(settings: Settings) -> GTFSData:
    """Load the GTFS tables needed for stop lookup and arrivals."""
    try:
        with _read_static_archive(settings) as archive:
            tables = {filename: _read_gtfs_table(archive, filename) for filename in TABLE_COLUMNS}
    except AppError:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise AppError(f"Could not read DDOT's static GTFS archive: {exc}") from exc

    for required in ("stops.txt", "stop_times.txt", "trips.txt", "routes.txt"):
        if tables[required].empty:
            raise AppError(f"The GTFS archive is missing required data in {required}.")
    return GTFSData(
        stops=tables["stops.txt"],
        stop_times=tables["stop_times.txt"],
        trips=tables["trips.txt"],
        routes=tables["routes.txt"],
        calendar=tables["calendar.txt"],
        calendar_dates=tables["calendar_dates.txt"],
    )


def resolve_stops(stop_number: str, data: GTFSData) -> list[Stop]:
    """Match the public stop number to one or more boardable GTFS stops."""
    stops = data.stops.copy()
    for column in ("stop_id", "stop_code", "stop_name", "stop_desc", "location_type"):
        if column not in stops:
            stops[column] = ""
    boardable = stops[stops["location_type"].isin(("", "0"))]
    matches = boardable[boardable["stop_code"].astype(str) == str(stop_number)]
    if matches.empty:
        matches = boardable[boardable["stop_id"].astype(str) == str(stop_number)]
    if matches.empty:
        raise AppError(
            f"Stop number {stop_number!r} was not found as a stop_code or stop_id in the DDOT schedule."
        )

    served_ids = set(data.stop_times["stop_id"].astype(str))
    matches = matches[matches["stop_id"].astype(str).isin(served_ids)]
    if matches.empty:
        raise AppError(f"Stop number {stop_number!r} has no scheduled bus service in the feed.")

    result = []
    for row in matches.drop_duplicates(subset=["stop_id"]).to_dict("records"):
        result.append(
            Stop(
                stop_id=str(row["stop_id"]),
                stop_code=str(row["stop_code"]),
                name=str(row["stop_name"]) or f"Stop {stop_number}",
                description=str(row["stop_desc"]),
            )
        )
    return result


def parse_gtfs_datetime(value: str, service_date: date) -> datetime | None:
    """Convert GTFS service time; hours may exceed 24 for overnight trips."""
    if not value:
        return None
    try:
        hours, minutes, seconds = (int(part) for part in value.split(":"))
        if hours < 0 or minutes not in range(60) or seconds not in range(60):
            return None
        midnight = datetime.combine(service_date, datetime.min.time(), tzinfo=DETROIT_TZ)
        return midnight + timedelta(hours=hours, minutes=minutes, seconds=seconds)
    except (TypeError, ValueError):
        return None


def _gtfs_date(value: str) -> date | None:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except (TypeError, ValueError):
        return None


def active_services_for_date(service_date: date, data: GTFSData) -> set[str]:
    """Get service IDs active on a date, including calendar exceptions."""
    active: set[str] = set()
    weekday = service_date.strftime("%A").lower()
    if not data.calendar.empty and weekday in data.calendar:
        for row in data.calendar.itertuples(index=False):
            start = _gtfs_date(getattr(row, "start_date", ""))
            end = _gtfs_date(getattr(row, "end_date", ""))
            if start and end and start <= service_date <= end and getattr(row, weekday) == "1":
                active.add(str(row.service_id))

    if not data.calendar_dates.empty:
        date_value = service_date.strftime("%Y%m%d")
        for row in data.calendar_dates[data.calendar_dates["date"] == date_value].itertuples(index=False):
            service_id = str(row.service_id)
            if str(row.exception_type) == "1":
                active.add(service_id)
            elif str(row.exception_type) == "2":
                active.discard(service_id)
    return active


def scheduled_departures(
    data: GTFSData, stop_ids: set[str], now: datetime, limit: int
) -> list[Departure]:
    """Return the next scheduled departures for the selected stop IDs."""
    stop_times = data.stop_times[data.stop_times["stop_id"].astype(str).isin(stop_ids)].copy()
    if "pickup_type" in stop_times:
        stop_times = stop_times[stop_times["pickup_type"].isin(("", "0"))]
    if stop_times.empty:
        return []

    trips = data.trips.copy()
    for column in ("trip_headsign", "direction_id"):
        if column not in trips:
            trips[column] = ""
    routes = data.routes.copy()
    for column in ("route_short_name", "route_long_name"):
        if column not in routes:
            routes[column] = ""

    upcoming: list[Departure] = []
    for offset in (-1, 0, 1):
        service_date = now.date() + timedelta(days=offset)
        service_ids = active_services_for_date(service_date, data)
        if not service_ids:
            continue
        eligible_trips = trips[trips["service_id"].astype(str).isin(service_ids)]
        joined = stop_times.merge(eligible_trips, on="trip_id", how="inner").merge(
            routes, on="route_id", how="left"
        )
        for row in joined.itertuples(index=False):
            scheduled_at = parse_gtfs_datetime(
                getattr(row, "arrival_time", "") or getattr(row, "departure_time", ""), service_date
            )
            if scheduled_at is None or scheduled_at < now:
                continue
            route = getattr(row, "route_short_name", "") or getattr(row, "route_long_name", "")
            destination = getattr(row, "trip_headsign", "")
            if not destination:
                direction = getattr(row, "direction_id", "")
                destination = f"Direction {direction}" if direction else "Destination unavailable"
            try:
                sequence = int(getattr(row, "stop_sequence", "0") or 0)
            except ValueError:
                sequence = 0
            upcoming.append(
                Departure(
                    route=str(route or getattr(row, "route_id", "?")),
                    destination=str(destination),
                    stop_id=str(row.stop_id),
                    trip_id=str(row.trip_id),
                    stop_sequence=sequence,
                    service_date=service_date,
                    scheduled_at=scheduled_at,
                )
            )
    upcoming.sort(key=lambda item: item.scheduled_at)
    return upcoming[:limit]


def _fetch_realtime_feed(url: str) -> gtfs_realtime_pb2.FeedMessage:
    try:
        response = requests.get(url, timeout=15)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise AppError(f"Could not fetch realtime feed: {exc}") from exc
    feed = gtfs_realtime_pb2.FeedMessage()
    try:
        feed.ParseFromString(response.content)
    except DecodeError as exc:
        raise AppError("The realtime endpoint returned invalid GTFS Realtime data.") from exc
    return feed


def parse_trip_updates(feed: gtfs_realtime_pb2.FeedMessage) -> TripUpdates:
    """Extract trip predictions and cancellations for matching scheduled trips."""
    timestamp = None
    if feed.header.HasField("timestamp"):
        timestamp = datetime.fromtimestamp(feed.header.timestamp, tz=DETROIT_TZ)

    updates: dict[tuple[str, str, int | None, str], StopPrediction] = {}
    canceled: set[tuple[str, str]] = set()
    canceled_relationships = {
        gtfs_realtime_pb2.TripDescriptor.CANCELED,
        gtfs_realtime_pb2.TripDescriptor.DELETED,
    }
    for entity in feed.entity:
        if not entity.HasField("trip_update") or not entity.trip_update.HasField("trip"):
            continue
        trip_update = entity.trip_update
        trip = trip_update.trip
        if not trip.trip_id:
            continue
        service_date = trip.start_date if trip.HasField("start_date") else ""
        if trip.schedule_relationship in canceled_relationships:
            canceled.add((trip.trip_id, service_date))
            continue

        for update in trip_update.stop_time_update:
            stop_id = update.stop_id if update.HasField("stop_id") else ""
            sequence = (
                int(update.stop_sequence)
                if update.HasField("stop_sequence") and update.stop_sequence
                else None
            )
            skipped = (
                update.schedule_relationship
                == gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.SKIPPED
            )
            timing = update.arrival if update.HasField("arrival") else (
                update.departure if update.HasField("departure") else None
            )
            predicted_time = None
            delay = None
            if timing is not None:
                if timing.HasField("time") and timing.time:
                    predicted_time = datetime.fromtimestamp(timing.time, tz=DETROIT_TZ)
                if timing.HasField("delay"):
                    delay = int(timing.delay)
            updates[(trip.trip_id, service_date, sequence, stop_id)] = StopPrediction(
                predicted_time, delay, skipped
            )
    return TripUpdates(updates, canceled, timestamp)


def fetch_trip_updates(settings: Settings) -> TripUpdates:
    return parse_trip_updates(_fetch_realtime_feed(settings.trip_updates_url))


def apply_trip_updates(departures: Iterable[Departure], feed: TripUpdates) -> list[Departure]:
    """Overlay predictions and remove canceled or skipped trips."""
    result: list[Departure] = []
    for departure in departures:
        date_key = departure.service_date.strftime("%Y%m%d")
        if (departure.trip_id, date_key) in feed.canceled or (departure.trip_id, "") in feed.canceled:
            continue
        candidate_keys = (
            (departure.trip_id, date_key, departure.stop_sequence, departure.stop_id),
            (departure.trip_id, "", departure.stop_sequence, departure.stop_id),
            (departure.trip_id, date_key, departure.stop_sequence, ""),
            (departure.trip_id, "", departure.stop_sequence, ""),
            (departure.trip_id, date_key, None, departure.stop_id),
            (departure.trip_id, "", None, departure.stop_id),
        )
        update = next((feed.updates[key] for key in candidate_keys if key in feed.updates), None)
        if update is None:
            result.append(departure)
            continue
        if update.skipped:
            continue

        live_at = update.time
        if live_at is None and update.delay_seconds is not None:
            live_at = departure.scheduled_at + timedelta(seconds=update.delay_seconds)
        delay = update.delay_seconds
        if live_at is not None and delay is None:
            delay = int((live_at - departure.scheduled_at).total_seconds())
        result.append(replace(departure, live_at=live_at, delay_seconds=delay))
    result.sort(key=lambda item: item.live_at or item.scheduled_at)
    return result


def _translated_text(translated) -> str:
    translations = list(translated.translation)
    for translation in translations:
        if translation.language.lower() in ("en", "en-us"):
            return translation.text
    return translations[0].text if translations else ""


def fetch_service_alerts(
    settings: Settings, route_ids: set[str], stop_ids: set[str], now: datetime
) -> list[str]:
    """Fetch active alerts scoped to the selected stop or its routes."""
    feed = _fetch_realtime_feed(settings.alerts_url)
    result: list[str] = []
    timestamp = int(now.timestamp())
    for entity in feed.entity:
        if not entity.HasField("alert"):
            continue
        alert = entity.alert
        periods = list(alert.active_period)
        if periods and not any(
            (not period.HasField("start") or period.start <= timestamp)
            and (not period.HasField("end") or period.end >= timestamp)
            for period in periods
        ):
            continue
        selectors = list(alert.informed_entity)
        relevant = not selectors
        for selector in selectors:
            if selector.HasField("route_id") and selector.route_id in route_ids:
                relevant = True
            if selector.HasField("stop_id") and selector.stop_id in stop_ids:
                relevant = True
            if not selector.HasField("route_id") and not selector.HasField("stop_id"):
                relevant = True
        if not relevant:
            continue
        header = _translated_text(alert.header_text)
        description = _translated_text(alert.description_text)
        text = header or description
        if text:
            result.append(text if not header or not description or header == description else f"{header}: {description}")
    return list(dict.fromkeys(result))


def _routes_at_stops(data: GTFSData, stop_ids: set[str]) -> set[str]:
    trip_ids = set(data.stop_times[data.stop_times["stop_id"].astype(str).isin(stop_ids)]["trip_id"])
    return set(data.trips[data.trips["trip_id"].isin(trip_ids)]["route_id"].astype(str))


def _clock(value: datetime, seconds: bool = False) -> str:
    pattern = "%I:%M:%S %p" if seconds else "%I:%M %p"
    return value.strftime(pattern).lstrip("0")


def build_display(
    settings: Settings, data: GTFSData, stops: list[Stop], now: datetime
) -> Group:
    stop_ids = {stop.stop_id for stop in stops}
    scheduled = scheduled_departures(data, stop_ids, now, settings.max_arrivals * 3)
    live_error = None
    trip_feed_time = None
    try:
        trip_updates = fetch_trip_updates(settings)
        departures = apply_trip_updates(scheduled, trip_updates)[: settings.max_arrivals]
        trip_feed_time = trip_updates.feed_timestamp
    except AppError as exc:
        departures = scheduled[: settings.max_arrivals]
        live_error = str(exc)

    table = Table(box=box.SIMPLE_HEAVY, expand=True, header_style="bold cyan")
    table.add_column("Route", style="bold", no_wrap=True, width=9)
    table.add_column("Destination", min_width=16)
    table.add_column("Scheduled", no_wrap=True, justify="right")
    table.add_column("Live", no_wrap=True, justify="right")
    table.add_column("In", no_wrap=True, justify="right", width=8)
    for index, departure in enumerate(departures):
        expected = departure.live_at or departure.scheduled_at
        minutes = max(0, int((expected - now).total_seconds() // 60))
        countdown = "Due" if minutes == 0 else f"{minutes} min"
        table.add_row(
            departure.route,
            departure.destination,
            _clock(departure.scheduled_at),
            _clock(departure.live_at) if departure.live_at else "—",
            countdown,
            style="bold green" if index == 0 else "",
        )
    if not departures:
        table.add_row("—", "No upcoming scheduled buses", "—", "—", "—")

    title = ", ".join(dict.fromkeys(stop.name for stop in stops))
    if len(stops) > 1:
        title += f" · {len(stops)} boarding points"
    subtitle = (
        f"DDOT stop {settings.stop_number}  ·  {now:%A, %b} {now.day}  ·  "
        f"{_clock(now, seconds=True)} Detroit time"
    )
    panel = Panel(table, title=title, subtitle=subtitle, border_style="blue", padding=(0, 1))

    footer: list[Text] = []
    if live_error:
        footer.append(Text(f"Live estimates unavailable: {live_error}", style="yellow"))
    elif trip_feed_time:
        footer.append(Text(f"Live feed updated {_clock(trip_feed_time, seconds=True)}", style="green"))
    else:
        footer.append(Text("Live feed connected", style="green"))

    try:
        alerts = fetch_service_alerts(settings, _routes_at_stops(data, stop_ids), stop_ids, now)
    except AppError as exc:
        alerts = []
        footer.append(Text(f"Service alerts unavailable: {exc}", style="dim"))
    if alerts:
        footer.append(Text("Service alert: " + " | ".join(alerts), style="bold yellow"))
    return Group(panel, *footer)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ddot-next",
        description="Show scheduled and real-time DDOT arrivals for the stop in .env.",
    )
    parser.add_argument("--watch", action="store_true", help="refresh the display continuously")
    parser.add_argument("--once", action="store_true", help="show one snapshot (the default)")
    parser.add_argument("--limit", type=int, help="number of upcoming departures to display")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    console = Console()
    try:
        settings = load_settings()
        if args.limit is not None:
            if args.limit < 1:
                raise AppError("--limit must be at least 1.")
            settings = replace(settings, max_arrivals=args.limit)
        data = load_gtfs(settings)
        stops = resolve_stops(settings.stop_number, data)
    except AppError as exc:
        console.print(f"[bold red]Unable to start:[/] {exc}")
        return 1

    try:
        if args.watch and not args.once:
            with Live(console=console, screen=True, refresh_per_second=4) as live:
                while True:
                    live.update(build_display(settings, data, stops, datetime.now(DETROIT_TZ)), refresh=True)
                    time.sleep(settings.refresh_seconds)
        else:
            console.print(build_display(settings, data, stops, datetime.now(DETROIT_TZ)))
    except KeyboardInterrupt:
        console.print("\n[dim]Arrivals display stopped.[/]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
