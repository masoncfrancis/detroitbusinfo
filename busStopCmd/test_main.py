from __future__ import annotations

import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
from google.transit import gtfs_realtime_pb2

from main import (
    Departure,
    GTFSData,
    StopPrediction,
    TripUpdates,
    active_services_for_date,
    apply_trip_updates,
    parse_gtfs_datetime,
    parse_trip_updates,
    resolve_stops,
    scheduled_departures,
)


DETROIT = ZoneInfo("America/Detroit")


def sample_data() -> GTFSData:
    return GTFSData(
        stops=pd.DataFrame(
            [{"stop_id": "internal-358", "stop_code": "358", "stop_name": "Woodward & Grand Blvd",
              "stop_desc": "", "location_type": "0"}]
        ),
        stop_times=pd.DataFrame(
            [{"trip_id": "trip-1", "arrival_time": "08:15:00", "departure_time": "08:15:00",
              "stop_id": "internal-358", "stop_sequence": "12", "pickup_type": "0"}]
        ),
        trips=pd.DataFrame(
            [{"route_id": "route-4", "service_id": "weekday", "trip_id": "trip-1",
              "trip_headsign": "Downtown", "direction_id": "0"}]
        ),
        routes=pd.DataFrame(
            [{"route_id": "route-4", "route_short_name": "4", "route_long_name": "Woodward"}]
        ),
        calendar=pd.DataFrame(
            [{"service_id": "weekday", "monday": "1", "tuesday": "1", "wednesday": "1",
              "thursday": "1", "friday": "1", "saturday": "0", "sunday": "0",
              "start_date": "20260101", "end_date": "20261231"}]
        ),
        calendar_dates=pd.DataFrame(columns=["service_id", "date", "exception_type"]),
    )


class GTFSHelpersTests(unittest.TestCase):
    def test_parse_gtfs_time_allows_hours_after_midnight(self) -> None:
        self.assertEqual(
            parse_gtfs_datetime("25:30:00", date(2026, 11, 26)),
            datetime(2026, 11, 27, 1, 30, tzinfo=DETROIT),
        )

    def test_stop_number_resolves_to_internal_stop_id(self) -> None:
        stops = resolve_stops("358", sample_data())
        self.assertEqual(stops[0].stop_id, "internal-358")
        self.assertEqual(stops[0].name, "Woodward & Grand Blvd")

    def test_calendar_exception_removes_weekly_service(self) -> None:
        data = sample_data()
        data.calendar_dates = pd.DataFrame(
            [{"service_id": "weekday", "date": "20261126", "exception_type": "2"}],
            columns=["service_id", "date", "exception_type"],
        )
        self.assertEqual(active_services_for_date(date(2026, 11, 26), data), set())

    def test_scheduled_departure_joins_route_and_destination(self) -> None:
        now = datetime(2026, 11, 26, 8, 0, tzinfo=DETROIT)
        departures = scheduled_departures(sample_data(), {"internal-358"}, now, 1)
        self.assertEqual(len(departures), 1)
        self.assertEqual(departures[0].route, "4")
        self.assertEqual(departures[0].destination, "Downtown")
        self.assertEqual(departures[0].scheduled_at, datetime(2026, 11, 26, 8, 15, tzinfo=DETROIT))


class RealtimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.departure = Departure(
            route="4", destination="Downtown", stop_id="stop-358", trip_id="trip-1",
            stop_sequence=12, service_date=date(2026, 11, 26),
            scheduled_at=datetime(2026, 11, 26, 8, 15, tzinfo=DETROIT),
        )

    def test_delay_is_applied_to_scheduled_time(self) -> None:
        updates = TripUpdates(
            updates={("trip-1", "20261126", 12, "stop-358"): StopPrediction(None, 180)},
            canceled=set(),
            feed_timestamp=None,
        )
        arrivals = apply_trip_updates([self.departure], updates)
        self.assertEqual(arrivals[0].live_at, datetime(2026, 11, 26, 8, 18, tzinfo=DETROIT))
        self.assertEqual(arrivals[0].delay_seconds, 180)

    def test_realtime_cancellation_removes_trip(self) -> None:
        feed = gtfs_realtime_pb2.FeedMessage()
        entity = feed.entity.add()
        entity.trip_update.trip.trip_id = "trip-1"
        entity.trip_update.trip.start_date = "20261126"
        entity.trip_update.trip.schedule_relationship = gtfs_realtime_pb2.TripDescriptor.CANCELED
        arrivals = apply_trip_updates([self.departure], parse_trip_updates(feed))
        self.assertEqual(arrivals, [])

    def test_realtime_update_matches_sequence_when_stop_id_is_missing(self) -> None:
        feed = gtfs_realtime_pb2.FeedMessage()
        entity = feed.entity.add()
        entity.trip_update.trip.trip_id = "trip-1"
        stop_update = entity.trip_update.stop_time_update.add()
        stop_update.stop_sequence = 12
        stop_update.arrival.delay = 60
        arrivals = apply_trip_updates([self.departure], parse_trip_updates(feed))
        self.assertEqual(arrivals[0].delay_seconds, 60)


if __name__ == "__main__":
    unittest.main()
