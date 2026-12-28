"""Poll and push share the same durable, replayable cursor."""

import uuid
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from services.notification_delivery import send_visible

from .analysis import analyze, fingerprint
from .models import Connection, Dispatch, LinkRequest, Proposal, Receipt, Work
from .planning import (
    _parse_deadline,
    instant,
    new_proposal,
    normalized,
    prepare_sessions,
    preview,
    valid_time,
)
from .providers import Problem, Reader, subscribe


def tomorrow():
    return timezone.localtime().replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)


def notice(p):
    if p.state not in ("pending", "applied"):
        return
    now = timezone.localtime()
    opts = p.box.options
    f = p.facts
    urgent = valid_time(f) and _parse_deadline(instant(f)) <= now + timedelta(days=1)
    if p.wake:
        now = max(now, p.wake.astimezone(now.tzinfo))
    hour = now.strftime("%H:%M")
    a, b = opts["quiet_start"], opts["quiet_end"]
    quiet = (a <= hour < b if a < b else hour >= a or hour < b) if a != b else False
    if urgent and not quiet:
        when = now
        key = f"{p.pk}-{p.revision}"
    else:
        t = datetime.strptime(b if urgent else opts["summary"], "%H:%M").time()
        when = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if when < now:
            when += timedelta(days=1)
        hh = when.strftime("%H:%M")
        if a != b and (a <= hh < b if a < b else hh >= a or hh < b):
            end = datetime.strptime(b, "%H:%M").time()
            when = when.replace(hour=end.hour, minute=end.minute) + timedelta(
                days=int(hh >= a and a > b)
            )
        key = f"{p.pk}-{p.revision}" if urgent else "summary-" + when.date().isoformat()
    Dispatch.objects.get_or_create(
        box=p.box, key=key, defaults=dict(due=when, proposal=p if urgent else None)
    )


def deliver(box):
    for item in Dispatch.objects.filter(
        box=box, state="pending", due__lte=timezone.now()
    ):
        if not Dispatch.objects.filter(pk=item.pk, state="pending").update(
            state="sending"
        ):
            continue
        rows = box.proposals.filter(
            Q(wake=None) | Q(wake__lte=timezone.now()),
            Q(state="pending") | Q(state="applied", receipt__automatic=True),
            notified=None,
            job__historical=False,
        )
        if item.proposal_id:
            rows = rows.filter(pk=item.proposal_id)
        else:
            rows = rows.exclude(facts__has_key="suggestion")
        ids = list(rows.values_list("pk", flat=True))
        if not ids:
            outcome = "obsolete"
        else:
            url = "/chat?mail=" + str(item.proposal_id or "open")
            body = (
                "Un changement demande ton attention."
                if item.proposal_id
                else "Ton résumé des courriels est prêt."
            )
            if box.options["details"] and item.proposal_id:
                body = item.proposal.facts["title"]
            try:
                sent = send_visible(box.user, "Planner", body, url)
                outcome = "sent" if sent else "no_device"
            except Exception:
                outcome = "unknown"
            rows.filter(pk__in=ids).update(notified=timezone.now())
        Dispatch.objects.filter(pk=item.pk).update(state=outcome)


def read_one(reader, job):
    box = reader.box
    msg = reader.message(job.ref)
    if msg and not box.user.profile.ai_consent_at:
        raise Problem("Consentement requis.", 403)
    stamp = fingerprint(msg) if msg else ""
    if stamp and stamp == job.fingerprint and job.state != "failed":
        Work.objects.filter(pk=job.pk).update(state="done", problem="")
        return
    historical = bool(msg and msg["sent"] < box.since)
    job.historical = historical
    if msg and not historical and box.state != "active":
        Work.objects.filter(pk=job.pk).update(state="waiting", historical=False)
        return
    facts = analyze(box, job, msg) if msg else []
    with transaction.atomic():
        current = (
            Connection.objects.select_for_update()
            .filter(
                pk=box.pk,
                version=box.version,
                user__profile__ai_consent_at__isnull=False,
                lease=box.lease,
            )
            .first()
        )
        if not current:
            raise Problem("Connexion modifiée.", 409)
        job.box = current
        if job.fingerprint != stamp:
            job.proposals.filter(state="pending").update(
                state="stale", proof="", revision=F("revision") + 1
            )
        job.state = "done"
        job.problem = ""
        job.fingerprint = stamp
        job.attempts = 0
        if msg:
            job.sender = msg["sender"]
            job.folder = msg["folder"]
            job.thread = msg["thread"]
            job.sent_at = msg["sent"]
        job.save()
        if not msg:
            job.proposals.update(proof="")
            return
        for fact in facts:
            p = new_proposal(
                job,
                fact,
                single=len(facts) == 1 and not msg["files"],
                source_ok=msg.get("verified", False),
            )
            prepare_sessions(p)
            if not historical:
                notice(p)
        if job.folder == "inbox":
            current.proposals.filter(
                job__thread=job.thread,
                job__sent_at__lt=job.sent_at,
                state="pending",
                facts__suggestion="followup",
            ).update(state="stale")


def followups(box):
    """An unanswered commitment produces a review item, never an outbound message."""
    if set(box.options["folders"]) != {"inbox", "sent"}:
        return
    cutoff = timezone.now() - timedelta(days=box.options["delay"])
    for p in box.proposals.filter(
        job__sent_at__lte=cutoff,
        job__folder="sent",
        facts__intent="promise",
        state__in=["pending", "applied"],
    ).select_related("job"):
        if box.jobs.filter(
            thread=p.job.thread, folder="inbox", sent_at__gt=p.job.sent_at
        ).exists():
            continue
        if box.proposals.filter(
            facts__related=str(p.pk), facts__suggestion="followup"
        ).exists():
            continue
        f = dict(
            kind="task",
            title=("Relancer · " + p.facts["title"])[:150],
            date=timezone.localdate().isoformat(),
            start="",
            end="",
            location="",
            intent="tentative",
            preparation=0,
            uncertainty="",
            related=str(p.pk),
            suggestion="followup",
        )
        box.proposals.create(
            job=p.job,
            original=f,
            facts=f,
            proof=p.proof,
            snapshot=preview(box, f),
            signature=normalized(f),
            note="Relance suggérée. Aucun courriel ne sera envoyé.",
        )


def sync(box, reader_factory=Reader):
    reader = reader_factory(box)
    if box.subscription.get("retry", 0) <= timezone.now().timestamp():
        try:
            subscribe(reader)
        except Problem:
            # A failed push subscription must never stop cursor repair.
            box.subscription["retry"] = (
                timezone.now() + timedelta(minutes=30)
            ).timestamp()
            Connection.objects.filter(pk=box.pk, version=box.version).update(
                subscription=box.subscription
            )
    complete = False
    for page in range(8):
        try:
            refs, cursor, complete = reader.changes(box.cursor)
        except Problem as exc:
            if exc.status not in (404, 410) or not box.cursor:
                raise
            box.cursor = {}
            continue
        with transaction.atomic():
            if not Connection.objects.filter(
                pk=box.pk, lease=box.lease, version=box.version
            ).update(cursor=cursor):
                return
            box.cursor = cursor
            box.jobs.bulk_create(
                [Work(box=box, version=box.version, ref=ref) for ref in refs],
                ignore_conflicts=True,
            )
            box.jobs.filter(
                version=box.version, ref__in=refs, state__in=["done", "gone"]
            ).update(state="queued")
            if complete:
                box.synced = timezone.now()
                Connection.objects.filter(pk=box.pk, lease=box.lease).update(
                    synced=box.synced
                )
                break
    jobs = box.jobs.filter(version=box.version)
    for job in jobs.filter(state="queued", due__lte=timezone.now()).order_by("id")[:20]:
        if not Connection.objects.filter(
            pk=box.pk, version=box.version, lease=box.lease
        ).update(lease_until=timezone.now() + timedelta(minutes=5)):
            return
        try:
            read_one(reader, job)
        except Problem as exc:
            if exc.status in (401, 403, 503):
                raise
            if exc.status in (404, 410):
                job.proposals.filter(state="pending").update(state="stale", proof="")
                job.state = "gone"
            elif exc.status == 429:
                job.due = tomorrow()
            else:
                job.state = "failed"
            job.problem = exc.reason[:180]
            job.save()
    remaining = jobs.filter(state="queued")
    updates = {
        "due": timezone.now()
        + timedelta(
            seconds=2
            if not complete or remaining.filter(due__lte=timezone.now()).exists()
            else 40
        ),
        "error": "",
    }
    if complete and not remaining.exists():
        if box.state == "import":
            updates["state"] = "review"
        if not jobs.filter(state__in=["failed", "waiting"]).exists():
            updates["analyzed"] = box.synced
    Connection.objects.filter(pk=box.pk, lease=box.lease).update(**updates)
    if (
        box.state == "active"
        and Connection.objects.filter(
            pk=box.pk,
            version=box.version,
            lease=box.lease,
            user__profile__ai_consent_at__isnull=False,
        ).exists()
    ):
        if complete and not remaining.exists():
            followups(box)
        deliver(box)


def tick(factory=Reader):
    now = timezone.now()
    LinkRequest.objects.filter(expires__lte=now).delete()
    Receipt.objects.filter(created__lt=now - timedelta(days=30)).delete()
    Proposal.objects.filter(updated__lt=now - timedelta(days=30)).exclude(
        state="pending"
    ).exclude(proof="").update(proof="")
    ready = Connection.objects.filter(
        Q(lease_until=None) | Q(lease_until__lt=now),
        due__lte=now,
        state__in=["active", "import", "review"],
    ).order_by("due")
    for pk in list(ready.values_list("pk", flat=True)[:50]):
        lease = uuid.uuid4()
        if not ready.filter(pk=pk).update(
            lease=lease, lease_until=now + timedelta(minutes=5)
        ):
            continue
        box = Connection.objects.get(pk=pk)
        try:
            if not box.user.profile.ai_consent_at or not box.consent_at:
                raise Problem("Analyse suspendue. Vérifie ton consentement IA.", 403)
            sync(box, factory)
        except Problem as exc:
            update = dict(
                error=exc.reason[:160],
                due=timezone.now() + timedelta(seconds=exc.delay),
            )
            if exc.status == 401:
                from .access import mark_expired

                if not mark_expired(box, exc):
                    continue
            Connection.objects.filter(pk=pk, lease=lease).update(**update)
        except Exception as exc:
            # Error classes are safe to log, provider exception strings can contain secrets.
            import logging

            logging.getLogger(__name__).error(
                "mail sync failed (%s)", type(exc).__name__
            )
            Connection.objects.filter(pk=pk, lease=lease).update(
                error="Analyse interrompue. Nouvelle tentative prévue.",
                due=timezone.now() + timedelta(minutes=2),
            )
        finally:
            Connection.objects.filter(pk=pk, lease=lease).update(
                lease=None, lease_until=None
            )
