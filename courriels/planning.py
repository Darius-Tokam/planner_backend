"""Decisions are bound to a specific owner, proof revision and calendar snapshot."""

import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import Reminder, ScheduledBlock, Task, UserPlace, UserProfile
from services.agent.tools import (
    cancel_scheduled_block,
    create_task,
    delete_task,
    manage_reminder,
    schedule_task_at,
    update_task,
)
from services.agent.tools.commun import _parse_deadline, _reservation_conflict
from services.commute import commute_parts
from services.scheduling.constraints import components, day_constraints
from services.scheduling.journeys import conflicts

from .analysis import fingerprint
from .models import Proposal, Receipt, Rule
from .providers import Problem, Reader, digest

LOCAL = ZoneInfo("America/Toronto")
MODELS = {"task": Task, "event": ScheduledBlock, "reminder": Reminder}


def instant(f):
    return f["date"] + ("T" + f["start"] if f.get("start") else "")


def normalized(f):
    return digest(
        [
            f["kind"],
            " ".join(f["title"].casefold().split()),
            f["date"],
            f["start"],
            f["end"],
            f["location"].casefold(),
        ]
    )


def valid_time(f):
    try:
        day = date.fromisoformat(f["date"])
        if day.isoformat() != f["date"]:
            return False
        for key in ("start", "end"):
            if not f[key]:
                continue
            t = datetime.strptime(f[key], "%H:%M").time()
            if t.strftime("%H:%M") != f[key]:
                return False
            at = datetime.combine(day, t, LOCAL)
            if key == "end" and f[key] < f["start"]:
                at += timedelta(days=1)
            if at.replace(fold=0).utcoffset() != at.replace(fold=1).utcoffset():
                return False
        if f["kind"] == "event":
            if not (f["start"] and f["end"] and f["start"] != f["end"]):
                return False
        elif f["end"] or (f["kind"] == "reminder" and not f["start"]):
            return False
        return True
    except (ValueError, TypeError):
        return False


def snapshot(user, kind, pk, lock=False):
    qs = MODELS[kind].objects.filter(user=user, pk=pk)
    if lock:
        qs = qs.select_for_update()
    obj = qs.first()
    if not obj:
        return {}
    values = list(qs.values())
    result = dict(id=obj.pk, kind=kind)
    if kind == "event":
        task = Task.objects.filter(user=user, pk=obj.task_id)
        if lock:
            task = task.select_for_update()
        if not task.first():
            return {}
        values += list(task.values())
        result.update(
            title=obj.task.title,
            date=obj.date.isoformat(),
            start=obj.start_time.strftime("%H:%M"),
            end=obj.end_time.strftime("%H:%M"),
            place_id=obj.task.place_id,
        )
    else:
        dt = obj.deadline if kind == "task" else obj.due_at
        result.update(
            title=obj.title,
            date=timezone.localtime(dt).date().isoformat() if dt else "",
            start=timezone.localtime(dt).strftime("%H:%M") if dt else "",
            end="",
        )
        if kind == "task":
            result.update(
                alert=timezone.localtime(obj.alert_at).strftime("%Y-%m-%dT%H:%M")
                if obj.alert_at
                else "",
                place_id=obj.place_id,
            )
    if kind != "reminder":
        blocks = ScheduledBlock.objects.filter(
            user=user, task_id=obj.task_id if kind == "event" else obj.pk
        ).order_by("id")
        if lock:
            blocks = blocks.select_for_update()
        values += list(blocks.values())
        if kind == "event":
            tail = blocks.filter(continuation_of=obj).first()
            if tail:
                result["end"] = tail.end_time.strftime("%H:%M")
            elif obj.ends_at_midnight:
                result["end"] = "00:00"
    return {**result, "hash": digest(values)}


def matches(user, f):
    qs = MODELS[f["kind"]].objects.filter(user=user)
    if f["kind"] == "task":
        qs = qs.filter(title__iexact=f["title"], completed=False)
    elif f["kind"] == "event":
        qs = qs.filter(
            task__user=user,
            task__title__iexact=f["title"],
            task__completed=False,
            continuation_of__isnull=True,
            actually_completed=False,
        )
    else:
        qs = qs.filter(title__iexact=f["title"], status="pending")
    return [snapshot(user, f["kind"], pk) for pk in qs.values_list("pk", flat=True)[:8]]


def preview(box, f):
    user = box.user
    rows = matches(user, f)
    out = {
        "matches": rows,
        "blocked": "",
        "place": None,
        "trips": [],
        "duplicate": False,
        "target": None,
    }
    if f["intent"] in ("change", "cancel", "fulfilled"):
        if len(rows) != 1:
            return dict(
                out,
                blocked="Identifie une seule cible dans ton planning avant de continuer.",
            )
        out["target"] = rows[0]
        if f["intent"] in ("cancel", "fulfilled"):
            return dict(
                out,
                blocked="Vérifie cette action dans le chat avec la confirmation habituelle.",
            )
    if not f["title"].strip():
        return dict(out, blocked="Ajoute un titre.")
    if not valid_time(f):
        return dict(
            out,
            blocked="Précise la date et les heures nécessaires, sans ambiguïté de fuseau.",
        )
    dt = _parse_deadline(instant(f))
    if dt.date() < timezone.localdate() or f["start"] and dt <= timezone.now():
        return dict(out, blocked="Échéance déjà passée.")
    if f["location"]:
        venues = [
            p
            for p in UserPlace.objects.filter(user=user, confirmed=True)
            if f["location"].casefold()
            in [x.strip().casefold() for x in [p.name, *p.aliases.split(",")]]
        ]
        if len(venues) != 1 or f["kind"] == "reminder":
            return dict(
                out,
                blocked="Choisis un lieu confirmé ou retire le lieu pour continuer.",
            )
        out["place"] = venues[0].pk
    for row in rows:
        if (
            row["date"] == f["date"]
            and row["start"] == (f["start"] or "00:00")
            and row["end"] == f["end"]
            and row.get("place_id") == out["place"]
        ):
            return dict(out, duplicate=True, blocked="Déjà dans le planning.")
    if out["target"] and out["place"] != out["target"].get("place_id"):
        return dict(out, blocked="Le lieu a changé. Vérifie la cible dans le planning.")
    if f["kind"] == "event":
        day = dt.date()
        start = dt.hour * 60 + dt.minute
        end = int(f["end"][:2]) * 60 + int(f["end"][3:])
        if end < start:
            end += 1440
        source = dict(
            type="requested_task",
            title=f["title"],
            date=f["date"],
            start_time=f["start"],
            end_time=f["end"],
        )
        ids = []
        task = None
        if out["target"]:
            block = ScheduledBlock.objects.get(user=user, pk=out["target"]["id"])
            task = block.task
            ids = [
                block.pk,
                *ScheduledBlock.objects.filter(
                    user=user, continuation_of=block
                ).values_list("pk", flat=True),
            ]
        if out["place"]:
            source.update(place_id=out["place"], place_name=f["location"])
        travel = commute_parts(task, user.profile, recurring=False)
        error = _reservation_conflict(
            user, day, start, end, source, commute=travel, exclude_ids=ids
        )
        if error:
            out["blocked"] = (
                error.public or error.message or "Conflit avec ton planning."
            )
        if out["place"]:
            base = day_constraints(user, day, hard_only=True, exclude_scheduled_id=ids)
            _, routes = conflicts(
                user, day, base, components(start, end, source, **(travel or {}))
            )
            out["trips"] = routes
    return out


def new_proposal(job, fact, single, *, source_ok=False):
    f = fact.model_dump()
    proof = f.pop("quote")
    box = job.box
    key = normalized(f)
    old = (
        box.proposals.filter(signature=key, job__sender=job.sender)
        .exclude(state="stale")
        .first()
    )
    if (
        old
        and old.facts["intent"] == f["intent"]
        and old.state in ("pending", "ignored", "applied", "duplicate")
    ):
        if old.job_id == job.pk:
            return old
        state = "duplicate"
    else:
        state = "pending"
    rules = box.rules.filter(sender=job.sender, kind=f["kind"]).filter(
        Q(expires=None) | Q(expires__gte=timezone.localdate())
    )
    if rules.filter(effect="ignore").exists():
        state = "ignored"
    snap = preview(box, f)
    if snap["duplicate"]:
        state = "duplicate"
    # A past day is known even when an event or reminder has an incomplete time.
    try:
        past_day = date.fromisoformat(f["date"]) < timezone.localdate()
    except (TypeError, ValueError):
        past_day = False
    if past_day and f["intent"] in ("confirmed", "tentative"):
        state = "past"
    p = Proposal.objects.create(
        box=box,
        job=job,
        signature=key,
        original=f,
        facts=f,
        proof=proof,
        snapshot=snap,
        state=state,
        note=snap["blocked"][:280],
    )
    if (
        os.getenv("MAIL_ENABLE_AUTO") == "1"
        and state == "pending"
        and single
        and box.state == "active"
        and source_ok
        and not job.historical
        and job.folder == "inbox"
        and f["intent"] == "confirmed"
        and not f["uncertainty"]
        and not snap["matches"]
        and not snap["blocked"]
        and not f["preparation"]
        and not f["location"]
        and f["kind"] == "task"
        and f["date"] in proof
        and (not f["start"] or f["start"] in proof)
        and box.options.get("auto")
        and rules.filter(effect="allow").exists()
    ):
        # Restrict autonomous writes to trusted sender policies and exact quoted dates.
        try:
            apply(p, automatic=True)
        except Problem as exc:
            p.refresh_from_db()
            p.note = exc.reason[:280]
            p.save(update_fields=["note"])
    return p


def prepare_sessions(p):
    """Offer optional work sessions. The user selects each one independently."""
    from services.agent.tools.find_free_slots import execute as vacancies

    f = p.facts
    minutes = f.get("preparation", 0)
    if (
        not minutes
        or not valid_time(f)
        or f["intent"] not in ("confirmed", "change")
        or p.state != "pending"
    ):
        return
    deadline = date.fromisoformat(f["date"])
    remaining = minutes
    for delta in range(1, 8):
        day = deadline - timedelta(days=delta)
        if day < timezone.localdate() or remaining <= 0:
            break
        duration = min(90, remaining)
        free = vacancies(
            p.box.user, date=day.isoformat(), min_duration_minutes=duration
        )
        choices = free.data.get("free_slots", []) if free.success else []
        if not choices:
            continue
        slot = choices[-1]
        start = slot["start_time"]
        end = (
            datetime.strptime(start, "%H:%M") + timedelta(minutes=duration)
        ).strftime("%H:%M")
        facts = dict(
            kind="event",
            title=("Préparer " + f["title"])[:150],
            date=day.isoformat(),
            start=start,
            end=end,
            intent="tentative",
            location="",
            uncertainty="",
            preparation=0,
            related=str(p.pk),
            suggestion="prep",
        )
        key = normalized(facts)
        if p.box.proposals.filter(signature=key).exists():
            continue
        view = preview(p.box, facts)
        if view["blocked"]:
            continue
        p.box.proposals.create(
            job=p.job,
            signature=key,
            proof=p.proof,
            original=facts,
            facts=facts,
            snapshot=view,
            note="Séance de préparation facultative.",
        )
        remaining -= duration


def ensure(result):
    if not result.success:
        raise Problem(result.public or result.message or "Écriture refusée.", 409)
    return result.data


def write(user, f, target, place):
    kw = dict(title=f["title"])
    if place:
        kw["place_id"] = place
    if f["kind"] == "event":
        if target:
            kw["scheduled_block_id"] = target["id"]
        result = ensure(
            schedule_task_at.execute(
                user, **kw, date=f["date"], start_time=f["start"], end_time=f["end"]
            )
        )
        return result["scheduled_block"]["id"]
    if f["kind"] == "reminder":
        result = ensure(
            manage_reminder.execute(
                user,
                **kw,
                action="update" if target else "create",
                reminder_id=target["id"] if target else None,
                due_at=instant(f),
            )
        )
        return result["reminder"]["id"]
    if target:
        t = Task.objects.get(user=user, pk=target["id"])
        if t.recurrence_id or (t.alert_at and t.alert_at != t.deadline):
            raise Problem(
                "Vérifie la série ou l’alerte personnalisée dans le planning.", 409
            )
        ensure(update_task.execute(user, task_id=t.pk, deadline=instant(f)))
        return t.pk
    data = ensure(create_task.execute(user, **kw, deadline=instant(f)))
    if data.get("deja_presente"):
        raise Problem("Cette tâche existe déjà.", 409)
    return data["task"]["id"]


@transaction.atomic
def apply(p, automatic=False):
    user = p.box.user
    User.objects.select_for_update().get(pk=user.pk)
    current = Proposal.objects.select_for_update().get(pk=p.pk, box__user=user)
    if current.state != "pending" or current.revision != p.revision:
        raise Problem("Décision déjà prise ou modifiée.", 409)
    f = p.facts
    snap = preview(p.box, f)
    if snap["blocked"]:
        raise Problem(snap["blocked"], 409)
    if digest(snap) != digest(p.snapshot):
        raise Problem(
            "Ton planning a changé. Recalcule la proposition avant de confirmer.", 409
        )
    target = snap["target"]
    if target and snapshot(user, f["kind"], target["id"], True) != target:
        raise Problem("La cible a changé.", 409)
    pk = write(user, f, target, snap["place"])
    after = snapshot(user, f["kind"], pk, True)
    if (
        not after
        or after["title"] != f["title"]
        or after["date"] != f["date"]
        or after["start"] != (f["start"] or "00:00")
        or after["end"] != f["end"]
    ):
        raise Problem("Relecture incohérente. Le lot a été annulé.", 409)
    p.receipt = dict(before=target, after=after, automatic=automatic)
    p.revision += 1
    p.state = "applied"
    p.note = "Ajout automatique vérifié." if automatic else "Modification vérifiée."
    p.save()


def undo(p):
    if p.state != "applied":
        raise Problem("Cette action ne peut plus être annulée.", 409)
    user = p.box.user
    after = p.receipt["after"]
    kind = after["kind"]
    pk = after["id"]
    if snapshot(user, kind, pk, True) != after:
        raise Problem(
            "Cet élément a changé depuis. Tes corrections sont conservées.", 409
        )
    before = p.receipt["before"]
    if before:
        prior = {
            **before,
            "start": before["start"] if kind != "task" or before["alert"] else "",
        }
        write(user, prior, after, before.get("place_id"))
        if snapshot(user, kind, pk).get("date") != prior["date"]:
            raise Problem("Rétablissement non vérifié.", 409)
    elif kind == "task":
        ensure(delete_task.execute(user, task_id=pk, confirm=True))
    elif kind == "reminder":
        ensure(manage_reminder.execute(user, action="cancel", reminder_id=pk))
    else:
        ensure(
            cancel_scheduled_block.execute(
                user, scheduled_block_id=pk, date=after["date"]
            )
        )
    if not before and (
        Reminder.objects.filter(user=user, pk=pk, status="pending").exists()
        if kind == "reminder"
        else bool(snapshot(user, kind, pk))
    ):
        raise Problem("Annulation non vérifiée.", 409)
    p.state = "undone"
    p.note = "Annulation vérifiée."
    p.revision += 1
    p.save()


def decide(user, cmd):
    """Re-read outside locks. All selected effects commit together or none do."""
    key = cmd.key
    hashed = digest(cmd.model_dump())
    previous = Receipt.objects.filter(user=user, key=key).first()
    if previous:
        if previous.digest != hashed:
            raise Problem("Clé déjà utilisée pour une autre demande.", 409)
        return previous.result
    requested = {s.id: s.revision for s in cmd.items}
    if len(requested) != len(cmd.items):
        raise Problem("Sélection répétée.")
    if cmd.action in ("accept", "edit"):
        readers = {}
        checked = {}
        for p in Proposal.objects.filter(
            box__user=user, pk__in=requested
        ).select_related("box", "job"):
            if p.box_id not in readers:
                readers[p.box_id] = Reader(p.box)
            if (
                p.state != "pending"
                or p.revision != requested[p.pk]
                or p.box.state not in ("active", "review")
            ):
                raise Problem("Décision périmée ou en attente de connexion.", 409)
            if p.job_id not in checked:
                mail = readers[p.box_id].message(p.job.ref)
                checked[p.job_id] = fingerprint(mail) if mail else None
            if not checked[p.job_id] or checked[p.job_id] != p.job.fingerprint:
                raise Problem(
                    "La source a changé ou n’est plus accessible. Synchronise la boîte.",
                    409,
                )
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        previous = Receipt.objects.filter(user=user, key=key).first()
        if previous:
            if previous.digest != hashed:
                raise Problem("Clé déjà utilisée.", 409)
            return previous.result
        rows = list(
            Proposal.objects.filter(box__user=user, pk__in=requested)
            .select_for_update()
            .select_related("box", "job")
            .order_by("pk")
        )
        if len(rows) != len(requested):
            raise Problem("Proposition inconnue.", 404)
        for p in rows:
            if p.revision != requested[p.pk]:
                raise Problem(
                    "Une autre décision a déjà été prise. Actualise la carte.", 409
                )
            if cmd.action in ("accept", "edit") and (
                checked.get(p.job_id) != p.job.fingerprint
                or not UserProfile.objects.filter(
                    user=user, ai_consent_at__isnull=False
                ).exists()
            ):
                raise Problem("Source ou consentement modifié.", 409)
            if cmd.action == "undo":
                undo(p)
                continue
            if (
                p.state != "pending"
                or p.box.state not in ("review", "active")
                or p.job.version != p.box.version
            ):
                raise Problem("Proposition indisponible. Vérifie la connexion.", 409)
            if cmd.action == "accept":
                apply(p)
                continue
            if cmd.action == "edit":
                if len(rows) != 1:
                    raise Problem("Modifie une carte à la fois.")
                p.facts.update(cmd.edit.model_dump(exclude_unset=True))
                p.snapshot = preview(p.box, p.facts)
                p.note = p.snapshot["blocked"][:280]
            elif cmd.action == "snooze":
                p.wake = timezone.now() + timedelta(days=1)
                p.notified = None
            else:
                p.state = "ignored"
                if cmd.action == "exclude":
                    Rule.objects.get_or_create(
                        box=p.box,
                        sender=p.job.sender,
                        kind=p.facts["kind"],
                        effect="ignore",
                    )
                    p.box.proposals.filter(
                        job__sender=p.job.sender,
                        facts__kind=p.facts["kind"],
                        state="pending",
                    ).exclude(pk=p.pk).update(state="ignored")
            p.revision += 1
            p.save()
        result = dict(
            action=cmd.action, changed=len(rows), ids=[str(p.pk) for p in rows]
        )
        Receipt.objects.create(user=user, key=key, digest=hashed, result=result)
        return result
