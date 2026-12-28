"""One directed journey between consecutive physical stops. No writes in a projection."""

from datetime import datetime, time, timedelta
from django.utils import timezone
from core.models import UserPlace
from services import routing
from .constraints import Constraint, hhmm, on_day

POLICY = "journey"


def at(day, minute):
    return timezone.make_aware(
        datetime.combine(day, time.min) + timedelta(minutes=minute)
    )


def stops(user, base, profile):
    activities = sorted(
        (c for c in base if c.kind == "activity" and c.source.get("place_id")),
        key=lambda c: (c.start, c.end),
    )
    if not activities:
        return []
    places = {p.pk: p for p in UserPlace.objects.filter(user=user, confirmed=True)}
    points = [
        (c, places[c.source["place_id"]])
        for c in activities
        if c.source["place_id"] in places
    ]
    homes = [p for p in places.values() if p.kind == "home"]
    if points and len(homes) == 1:
        if profile.start_from_home and not points[0][0].source.get("continuation"):
            points.insert(0, (None, homes[0]))
        if profile.return_home and not points[-1][0].source.get("continues"):
            points.append((None, homes[0]))
    return points


def project(user, day, base, *, gps=None, due=None):
    """Return unclipped constraints (may cross midnight) and user-readable facts."""
    profile = user.profile
    points = stops(user, base, profile)
    parts, facts = [], []
    if not points:
        return parts, facts
    if gps:
        points = [(None, gps)] + [
            (c, p) for c, p in points if c and at(day, c.start) > timezone.now()
        ][:1]
    if points and points[0][0] and not points[0][0].source.get("continuation"):
        points.insert(0, (None, None))

    def resolve(pair):
        (prev, a), (nxt, b) = pair
        returning = nxt is None
        margin = 0 if returning else profile.safety_margin_minutes
        prep = 0 if returning else profile.prep_time_minutes
        moment = prev.end if returning else nxt.start - margin
        if due is not None and not -2 <= moment - due <= 180:
            return [], None
        if a is None:
            estimate = None
        else:
            estimate = routing.estimate(
                a,
                b,
                at(day, moment),
                depart=returning,
                mode=a.travel_mode if returning else b.travel_mode,
                gps=bool(gps),
            )
        if (
            estimate is None
            and b.travel_minutes
            and not returning
            and a is not None
            and a.kind == "home"
            and not gps
        ):
            estimate = dict(
                minutes=b.travel_minutes,
                provider="Durée déclarée depuis la maison",
                mode=b.travel_mode,
            )
        fact = dict(
            origin=a.name if a else "Départ à préciser",
            destination=b.name,
            destination_id=b.pk,
            title=(nxt or prev).source["title"],
            returning=returning,
        )
        if estimate is None:
            return [], dict(
                fact,
                status="unknown",
                reason="missing_origin" if not a else "route_unavailable",
            )
        duration = estimate["minutes"]
        if not duration:
            return [], None
        start = moment if returning else moment - duration
        end = start + duration

        def clock(m):
            return hhmm(m % 1440)

        fact.update(
            estimate,
            status="estimated",
            departure=clock(start),
            arrival=clock(end),
            departure_date=(day + timedelta(days=start // 1440)).isoformat(),
            arrival_date=(day + timedelta(days=end // 1440)).isoformat(),
            margin=margin,
            prep=prep,
            shortfall=max(0, prev.end - start + prep) if prev else 0,
        )
        if gps:
            now = timezone.localtime()
            fact["shortfall"] = max(0, now.hour * 60 + now.minute - start + prep)
        src = dict((nxt or prev).source, journey=fact)
        spans = [
            Constraint(
                start, end, "transport", src, POLICY, "after" if returning else "before"
            )
        ]
        if prep:
            spans.append(
                Constraint(start - prep, start, "preparation", src, POLICY, "before")
            )
        if margin:
            spans.append(
                Constraint(end, end + margin, "safety_margin", src, POLICY, "before")
            )
        return spans, fact

    pairs = list(zip(points, points[1:]))
    if len(pairs) > 1 and routing.enabled():
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connections

        def run(pair):
            try:
                return resolve(pair)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(run, pairs))
    else:
        results = map(resolve, pairs)
    for intervals, fact in results:
        parts.extend(intervals)
        if fact:
            facts.append(fact)
    return parts, facts


def for_date(user, day, gps=None):
    from .constraints import fixed_constraints

    return project(user, day, fixed_constraints(user, day, routes=False), gps=gps)


def conflicts(user, day, base, additions):
    """Rebuild incident edges for an insertion. Do not keep the obsolete A -> C edge."""
    from .constraints import fixed_constraints

    kept = [c for c in base if c.policy != POLICY or c.source.get("spillover")]
    proposed, facts = project(user, day, kept + additions)
    hits = []
    if not proposed:
        return hits, facts
    original, _ = project(user, day, kept)

    def marker(c):
        f = c.source["journey"]
        return c.start, c.end, c.kind, f["origin"], f["destination"]

    unchanged = {marker(c) for c in original}
    for route in proposed:
        candidates = additions if marker(route) in unchanged else kept + additions
        for c in candidates:
            if c.movable or not c.overlaps(route.start, route.end):
                continue
            detail = route.as_dict((c.start, c.end))
            detail.update(
                date=day.isoformat(), requested_kind=c.kind, with_source=c.source
            )
            hits.append(detail)
        if marker(route) not in unchanged:
            for sign in (-1, 1):
                for part in on_day([route], -1440 * sign):
                    other = day + timedelta(days=sign)
                    for c in fixed_constraints(user, other, routes=False):
                        if c.overlaps(part.start, part.end):
                            hits.append(
                                dict(
                                    part.as_dict((c.start, c.end)),
                                    date=other.isoformat(),
                                    with_source=c.source,
                                )
                            )
    return hits, facts


def available(user, day, constraints, venue, duration, earliest, latest, *, previews=None):
    """Offer only times rechecked for the new A -> B -> C chain."""
    from .placement import free_gaps, _merge_intervals

    base = [c for c in constraints if c.policy != POLICY or c.source.get("spillover")]
    gaps = free_gaps(
        _merge_intervals([(c.start, c.end) for c in base]), earliest, latest
    )
    result = []
    for lo, hi in gaps:
        if hi - lo < duration:
            continue
        # Each proposal may affect both sides of the insertion. A change in
        # rush-hour duration gets a bounded second check, not a minute scan.
        start = lo
        for _ in range(3):
            if start + duration > hi:
                break
            src = dict(
                type="candidate",
                id=0,
                title="Proposition",
                place_id=venue.pk,
                date=day.isoformat(),
                start_time=hhmm(start),
                end_time=hhmm(start + duration),
            )
            item = Constraint(start, start + duration, "activity", src)
            parts, _ = project(user, day, base + [item])
            incoming = [
                c
                for c in parts
                if c.source["type"] == "candidate" and c.direction == "before"
            ]
            begin = min([start] + [c.start for c in incoming])
            if begin < lo:
                start += lo - begin
                continue
            if any(c.overlaps(item.start, item.end) for c in parts):
                break
            hits, facts = conflicts(user, day, base, [item])
            if hits:
                break
            if previews is not None:
                previews[hhmm(start)] = [
                    f for f in facts
                    if f["origin"] == venue.name or f["destination_id"] == venue.pk
                ]
            result.append((start, start + duration))
            break
        if len(result) >= 5:
            break
    return result
