"""Direct STS trips from an explicitly configured local GTFS export, valid service days only."""

import csv
import io
from datetime import timedelta
from functools import lru_cache
from math import asin, cos, radians, sin, sqrt, ceil
from pathlib import Path
from zipfile import ZipFile


def metres(a, b):
    dx, dy = radians(a[0] - b[0]), radians(a[1] - b[1])
    return 12742000 * asin(
        sqrt(
            sin(dy / 2) ** 2
            + cos(radians(a[1])) * cos(radians(b[1])) * sin(dx / 2) ** 2
        )
    )


def seconds(t):
    h, m, s = map(int, t.split(":"))
    return h * 3600 + m * 60 + s


@lru_cache(maxsize=2)
def feed(path, stamp):
    with ZipFile(path) as z:

        def rows(name):
            with z.open(name + ".txt") as fp:
                yield from csv.DictReader(io.TextIOWrapper(fp, encoding="utf-8-sig"))

        days, trips = {}, {}
        for row in rows("calendar_dates"):
            if row["exception_type"] == "1":
                days.setdefault(row["date"], set()).add(row["service_id"])
        stops = {
            r["stop_id"]: (r["stop_name"], (float(r["stop_lon"]), float(r["stop_lat"])))
            for r in rows("stops")
        }
        routes = {r["route_id"]: r["route_short_name"] for r in rows("routes")}
        for row in rows("trips"):
            trips[row["trip_id"]] = (row["service_id"], routes[row["route_id"]], [])
        for row in rows("stop_times"):
            trips[row["trip_id"]][2].append(
                (
                    int(row["stop_sequence"]),
                    row["stop_id"],
                    seconds(row["departure_time"]),
                    seconds(row["arrival_time"]),
                    row.get("pickup_type") != "1",
                    row.get("drop_off_type") != "1",
                )
            )
        for _, _, events in trips.values():
            events.sort()
        return days, stops, list(trips.values())


def direct(path, origin, destination, when, depart):
    days, stops, trips = feed(path, Path(path).stat().st_mtime_ns)

    # Conservative pedestrian allowance. Never report this as measured road distance.
    def nearby(coords):
        return {
            k: ceil(d * 1.4 / 70) * 60
            for k, (_, point) in stops.items()
            if (d := metres(coords, point)) <= 600
        }

    origins, destinations = nearby(origin), nearby(destination)
    target = when.hour * 3600 + when.minute * 60 + when.second
    candidates = []
    for offset in (-1, 0, 1):
        services = days.get((when + timedelta(days=offset)).strftime("%Y%m%d"), set())
        for service, number, events in trips:
            if service not in services:
                continue
            boarding = None
            for _, stop, out, arr, pickup, dropoff in events:
                if boarding and stop in destinations and dropoff:
                    first, begin = boarding
                    end = arr + offset * 86400 + destinations[stop]
                    if 0 < end - begin and (
                        begin >= target if depart else end <= target
                    ):
                        cost = end - target if depart else target - begin
                        if cost <= 4 * 3600:
                            candidates.append(
                                (
                                    cost,
                                    end - begin,
                                    number,
                                    first,
                                    stop,
                                    begin + origins[first],
                                    arr + offset * 86400,
                                )
                            )
                if stop in origins and pickup:
                    begin = out + offset * 86400 - origins[stop]
                    if not boarding or begin > boarding[1]:
                        boarding = (stop, begin)
    if not candidates:
        return None
    cost, duration, line, a, b, start, end = min(candidates)

    def clock(t):
        return f"{(t // 3600) % 24:02d}:{t // 60 % 60:02d}"

    return dict(
        provider="STS · horaires publiés",
        minutes=ceil(cost / 60),
        ride_minutes=ceil((end - start) / 60),
        line=line,
        board=stops[a][0],
        alight=stops[b][0],
        bus_time=clock(start),
        bus_arrival=clock(end),
        includes_wait=True,
        walk_estimated=True,
        mode="transit",
    )
