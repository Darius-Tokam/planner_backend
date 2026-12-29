import json
import os
import secrets
import time
import uuid
from datetime import date
from functools import wraps
from typing import Literal

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from pydantic import Field, ValidationError, field_validator
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework_simplejwt.authentication import JWTAuthentication

from .access import configured as enabled
from .access import inspect
from .analysis import Kind, Strict, limit
from .models import Connection, Proposal, Rule, Usage
from .planning import decide
from .providers import Problem, begin, decode, digest, finish, revoke


class Options(Strict):
    folders: list[Literal["inbox", "sent"]] = Field(min_length=1, max_length=2)
    days: Literal[0, 30, 90] = 30
    context: Literal["studies", "personal", "work"] = "personal"
    exclude: list[str] = Field(default_factory=list, max_length=80)
    documents: bool = False
    consent: Literal[True]
    details: bool = False
    summary: str = "08:00"
    quiet_start: str = "22:00"
    quiet_end: str = "07:00"
    delay: int = Field(default=3, ge=1, le=60)

    @field_validator("summary", "quiet_start", "quiet_end")
    @classmethod
    def clock(cls, value):
        return time.strftime("%H:%M", time.strptime(value, "%H:%M"))

    @field_validator("exclude")
    @classmethod
    def excluded(cls, values):
        if any(len(x) > 254 or "@" not in x for x in values):
            raise ValueError("Adresse incorrecte.")
        return [x.strip().casefold() for x in values]


class Selection(Strict):
    id: uuid.UUID
    revision: int = Field(ge=1)


class Edit(Strict):
    title: str = Field(default="", min_length=1, max_length=150)
    kind: Kind = "task"
    date: str = Field(default="", max_length=10)
    start: str = Field(default="", max_length=5)
    end: str = Field(default="", max_length=5)
    location: str = Field(default="", max_length=120)


class Decision(Strict):
    items: list[Selection] = Field(min_length=1, max_length=50)
    key: uuid.UUID
    action: Literal["accept", "edit", "ignore", "snooze", "exclude", "undo"]
    edit: Edit = Field(default_factory=Edit)


class Policy(Strict):
    sender: str = Field(min_length=3, max_length=254)
    kind: Kind
    effect: Literal["allow", "ignore", "role", "prefer"]
    label: str = Field(default="", max_length=120)
    expires: date | None = None


def rule_matches(box, policy):
    if box.state not in ("review", "active"):
        raise Problem("Termine d’abord la configuration de la boîte.", 409)
    sender = policy.sender.strip().casefold()
    if policy.effect == "allow" and (
        policy.kind != "task" or os.getenv("MAIL_ENABLE_AUTO") != "1"
    ):
        raise Problem("Autorisation indisponible pour ce type.", 403)
    if policy.effect in ("role", "prefer") and not policy.label.strip():
        raise Problem("Indique le contexte à retenir.")
    if "@" not in sender or policy.expires and policy.expires < timezone.localdate():
        raise Problem("Adresse ou expiration invalide.")
    rows = box.proposals.filter(job__sender=sender, facts__kind=policy.kind)
    return sender, rows


def endpoint(methods):
    def decorator(fn):
        @api_view(methods)
        @authentication_classes([JWTAuthentication])
        @wraps(fn)
        def view(request, *args, **kwargs):
            try:
                if (
                    not hasattr(request.user, "profile")
                    or request.user.profile.is_anonymous
                ):
                    raise Problem("Crée un compte pour relier une boîte.", 403)
                if request.method == "POST" and not isinstance(request.data, dict):
                    raise Problem("Demande invalide.")
                result = fn(request, *args, **kwargs)
                return Response(result, headers={"Cache-Control": "no-store"})
            except Problem as exc:
                return Response(
                    {"detail": exc.reason},
                    status=409 if exc.status == 401 else exc.status,
                )
            except (ValidationError, ValueError, TypeError, KeyError):
                return Response(
                    {"detail": "Vérifie les champs de ta demande."}, status=400
                )

        return view

    return decorator


def rule_suggestions(box):
    """Derive opt-in proposals from distinct manual decisions within the same mailbox."""
    from collections import Counter

    if box.state not in ("review", "active"):
        return []
    counts = Counter()
    active_rules = set(box.rules.values_list("sender", "kind", "effect"))
    history = (
        box.proposals.filter(
            state="applied", receipt__automatic=False, job__folder="inbox"
        )
        .order_by("-updated")
        .values_list("job_id", "job__sender", "original", "facts")[:150]
    )
    seen = set()
    for job, sender, original, f in history:
        if (
            f.get("suggestion")
            or f.get("uncertainty")
            or f.get("intent") != "confirmed"
        ):
            continue
        kind = f["kind"]
        start = f.get("start")
        if start and start != original.get("start"):
            effect, label = (
                "prefer",
                f"Proposer {start} si l’heure manque. Demander confirmation.",
            )
        elif (
            kind == "task"
            and f == original
            and os.getenv("MAIL_ENABLE_AUTO") == "1"
            and box.options.get("auto")
        ):
            effect, label = "allow", ""
        else:
            continue
        if (sender, kind, effect) in active_rules or (job, kind, effect) in seen:
            continue
        seen.add((job, kind, effect))
        counts[(sender, kind, effect, label)] += 1
    return [
        {"sender": sender, "kind": kind, "effect": effect, "label": label, "count": n}
        for (sender, kind, effect, label), n in counts.most_common(3)
        if n >= 3
    ]


def connection_info(box):
    jobs = box.jobs.filter(version=box.version)
    return {
        "id": box.pk,
        "provider": box.provider,
        "address": box.address,
        "state": box.state,
        "connected": inspect(box)["connected"],
        "options": box.options,
        "synced": box.synced,
        "analyzed": box.analyzed,
        "error": box.error,
        "version": box.version,
        "backlog": jobs.filter(state__in=["queued", "waiting"]).count(),
        "problems": list(
            jobs.exclude(problem="").values_list("problem", flat=True).distinct()[:4]
        ),
        "suggestions": rule_suggestions(box),
        "rules": list(
            box.rules.values("id", "sender", "kind", "label", "effect", "expires")
        ),
    }


def visible(user):
    return Proposal.objects.filter(
        box__user=user, box__state__in=["active", "review", "import"]
    ).select_related("box", "job")


def waiting(user):
    return visible(user).filter(
        Q(wake=None) | Q(wake__lte=timezone.now()), state="pending"
    )


def card(p):
    return {
        "id": p.pk,
        "box": p.box_id,
        "sender": p.job.sender,
        "when": p.job.sent_at,
        "state": p.state,
        "revision": p.revision,
        "proof": p.proof,
        "note": p.note,
        "facts": p.facts,
        "origin": p.box.address,
        "history": p.job.historical,
        "snapshot": p.snapshot,
        "automatic": p.receipt.get("automatic", False),
        "updated": p.updated,
    }


@endpoint(["GET"])
def overview(request):
    user = request.user
    boxes = Connection.objects.filter(user=user).order_by("since")
    return {
        "count": waiting(user).count(),
        "boxes": [connection_info(b) for b in boxes],
        "providers": {provider: enabled(provider, user.pk) for provider in ("gmail", "outlook")},
        "automation": os.getenv("MAIL_ENABLE_AUTO") == "1",
        "consent": bool(user.profile.ai_consent_at),
        "budgets": [
            {
                "bucket": x.bucket,
                "used": x.measured,
                "held": x.unknown + x.reserved,
                "limit": limit(x.bucket),
            }
            for x in Usage.objects.filter(user=user, date=timezone.localdate())
        ],
    }


@endpoint(["GET"])
def proposals(request):
    query = request.query_params
    qs = visible(request.user)
    state = query.get("state", "pending")
    if query.get("id"):
        qs = qs.filter(pk=uuid.UUID(query["id"]))
    elif state == "pending":
        qs = waiting(request.user)
    elif state == "applied":
        qs = qs.filter(state="applied")
    else:
        qs = qs.exclude(state="pending")
    if query.get("box"):
        qs = qs.filter(box_id=uuid.UUID(query["box"]))
    offset = max(0, int(query.get("offset", 0)))
    return {
        "count": qs.count(),
        "items": [card(p) for p in qs.order_by("-updated", "id")[offset : offset + 50]],
    }


@endpoint(["POST"])
def decision(request):
    cmd = Decision.model_validate(request.data)
    if cmd.action in ("accept", "edit") and not request.user.profile.ai_consent_at:
        raise Problem("Analyse IA désactivée dans le profil.", 403)
    return decide(request.user, cmd)


@endpoint(["POST"])
def start(request):
    data = request.data
    target = uuid.UUID(data["target"]) if data.get("target") else None
    if not request.user.profile.ai_consent_at:
        raise Problem("Active l’analyse IA dans ton profil.", 403)
    return {"url": begin(request.user, data["provider"], target)}


@endpoint(["POST"])
def manage(request, pk, action):
    data = request.data
    with transaction.atomic():
        box = (
            Connection.objects.select_for_update()
            .filter(pk=pk, user=request.user)
            .first()
        )
        if not box:
            raise Problem("Boîte inconnue.", 404)
        if data.get("version") != box.version:
            raise Problem("La connexion a changé. Actualise les réglages.", 409)
        now = timezone.now()
        if action == "disconnect" and data.get("confirm") is True:
            # Remove the local capability before contacting a remote service.
            box.delete()
        elif not request.user.profile.ai_consent_at:
            raise Problem("Accorde le consentement IA dans le profil.", 403)
        elif action == "setup" and box.state != "expired":
            options = Options.model_validate(data["options"]).model_dump()
            if not enabled(box.provider, request.user.pk) or not settings.OPENAI_API_KEY:
                raise Problem("Connexion ou analyse IA non configurée.", 503)
            scope = ("folders", "exclude", "days", "documents", "context")
            if box.state != "setup" and all(
                sorted(box.options.get(k, [])) == sorted(options[k])
                if k in ("folders", "exclude")
                else box.options.get(k, "personal" if k == "context" else None)
                == options[k]
                for k in scope
            ):
                # A notification setting must never invalidate an accepted receipt.
                box.options = {**box.options, **options}
                box.save(update_fields=["options"])
                from .worker import notice

                box.dispatch_set.filter(state="pending").delete()
                for p in box.proposals.filter(
                    Q(state="pending") | Q(state="applied", receipt__automatic=True),
                    job__historical=False,
                    notified=None,
                ):
                    if not p.facts.get("suggestion"):
                        notice(p)
                return {"ok": True, "retained": True}
            # Reset the extraction scope without deleting any calendar object.
            box.jobs.all().delete()
            box.rules.all().delete()
            box.dispatch_set.all().delete()
            box.since = now
            box.options = {**options, "auto": False}
            box.version += 1
            box.cursor = {}
            box.synced = box.analyzed = None
            box.consent_at = now
            box.state = "import"
            box.error = ""
            box.lease = box.lease_until = None
            box.due = now
            box.save()
        elif (
            action == "activate"
            and box.state == "review"
            and isinstance(data.get("auto"), bool)
        ):
            if data["auto"] and os.getenv("MAIL_ENABLE_AUTO") != "1":
                raise Problem("L’ajout automatique est désactivé pour ce pilote.", 403)
            box.options = {**box.options, "auto": data["auto"]}
            box.state = "active"
            box.due = now
            box.jobs.filter(state="waiting").update(state="queued")
            box.save()
        elif action == "sync" and box.state in ("active", "review", "import"):
            box.jobs.filter(state="failed").update(state="queued", due=now)
            box.due = now
            box.save(update_fields=["due"])
        elif action == "pause-auto" and box.state == "active":
            box.options = {**box.options, "auto": False}
            box.save(update_fields=["options"])
        elif action == "delete-rule":
            box.rules.filter(pk=int(data["rule"])).delete()
        elif action in ("preview-rule", "allow-rule") and box.state in (
            "review",
            "active",
        ):
            policy = Policy.model_validate(data["policy"])
            sender, rows = rule_matches(box, policy)
            sample = list(rows.order_by("id").values_list("id", "revision", "state"))
            token = salted_hmac(
                "courriels.preview",
                digest([box.user_id, box.pk, box.version, policy.model_dump(), sample]),
                algorithm="sha256",
            ).hexdigest()
            if action == "preview-rule":
                return {
                    "preview": token,
                    "count": len(sample),
                    "blocked": sum(bool(row.snapshot.get("blocked")) for row in rows),
                }
            if not secrets.compare_digest(token, str(data.get("preview", ""))):
                raise Problem("Refais la simulation de la règle.", 409)
            Rule.objects.update_or_create(
                box=box,
                sender=sender,
                kind=policy.kind,
                effect=policy.effect,
                defaults={"expires": policy.expires, "label": policy.label},
            )
        else:
            raise Problem("Action indisponible dans cet état.", 409)
    if action == "disconnect":
        return {"disconnected": True, "revoked": revoke(box)}
    return {"ok": True}


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def callback(request, provider):
    try:
        finish(provider, request.GET.get("state", ""), request.GET.get("code", ""))
        outcome = "ok"
    except (Problem, KeyError, ValueError):
        outcome = "interrompue"
    return HttpResponse(
        status=303,
        headers={
            "Location": f"../retour/{outcome}/",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


def oauth_result(request, outcome):
    text = (
        "Compte relié. Retourne dans Planner pour choisir les dossiers à analyser."
        if outcome == "ok"
        else "Connexion interrompue. Retourne dans Planner et vérifie le compte choisi."
    )
    return HttpResponse(
        text,
        content_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([])
def events(request, provider):
    if provider == "outlook" and "validationToken" in request.GET:
        return HttpResponse(
            request.GET["validationToken"][:2048], content_type="text/plain"
        )
    now = timezone.now()
    boxes = Connection.objects.filter(
        provider=provider, state__in=["active", "review", "import"]
    )
    try:
        if provider == "gmail":
            from google.auth.transport.requests import Request
            from google.oauth2.id_token import verify_oauth2_token

            audience = os.environ["MAIL_PUBLIC_URL"].rstrip("/") + "/events/gmail/"
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                raise ValueError()
            claims = verify_oauth2_token(auth[7:], Request(), audience=audience)
            if (
                claims["email"] != os.environ["MAIL_GMAIL_PUSH_EMAIL"]
                or claims.get("email_verified") is not True
            ):
                raise ValueError()
            body = json.loads(decode(request.data["message"]["data"]))
            boxes.filter(address__iexact=body["emailAddress"]).update(due=now)
        elif provider == "outlook":
            for item in request.data["value"]:
                for box in boxes.filter(subscription__id=item["subscriptionId"]):
                    if not secrets.compare_digest(
                        str(item.get("clientState", "")), box.subscription["state"]
                    ):
                        raise ValueError()
                    if "/messages/" not in item["resource"].lower():
                        raise ValueError()
                    Connection.objects.filter(pk=box.pk).update(due=now)
        else:
            raise ValueError()
    except Exception:  # noqa: BLE001 - reject unverifiable callbacks without leaking provider details
        return Response(status=403)
    return Response(status=202)
