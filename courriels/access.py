"""Connection state shared by the two agents and the settings UI."""

from django.utils import timezone
from . import providers
from .models import Connection

READABLE = ("active", "import", "review")


def configured(provider, user_id=None):
    try:
        providers.require_account(provider, user_id)
        providers.config(provider)
        providers.cipher()
        return True
    except providers.Problem:
        return False


def mark_expired(box, problem):
    """A worker carrying an old access failure cannot invalidate a new grant."""
    if (
        Connection.objects.filter(
            pk=box.pk, version=box.version, credential=box.credential, state=box.state
        )
        .exclude(state="expired")
        .update(
            state="expired",
            options={**box.options, "resume": box.state},
            error=problem.reason,
        )
    ):
        box.state = "expired"
        box.error = problem.reason
        return True
    return False


def inspect(box, verify=False):
    state = box.state
    reason = box.error
    verified = False
    if state != "expired" and verify:
        try:
            providers.access(box)
            verified = True
            reason = ""
        except providers.Problem as exc:
            state = (
                "expired" if exc.status == 401 and mark_expired(box, exc) else "unknown"
            )
            reason = exc.reason
    elif state != "expired" and reason:
        state = "unknown"
    return dict(
        id=str(box.pk),
        provider=box.provider,
        address=box.address,
        state=state,
        connected=None if state == "unknown" else state != "expired",
        readable=state in READABLE and bool(box.consent_at),
        verified=verified,
        synced=box.synced.isoformat() if box.synced else None,
        analyzed=box.analyzed.isoformat() if box.analyzed else None,
        error=reason,
    )


def describe(user, provider=None, verify=False):
    card = {"kind": "connections"}
    if provider in providers.CONFIG:
        card["provider"] = provider
    if user.profile.is_anonymous or not user.profile.ai_consent_at:
        return dict(
            status="account_required"
            if user.profile.is_anonymous
            else "consent_required",
            connections=[],
            mail_card=card,
        )
    boxes = Connection.objects.filter(user=user).order_by("since")
    if provider:
        boxes = boxes.filter(provider=provider)
    entries = [inspect(box, verify) for box in boxes if providers.account_allowed(box.provider, user.pk)]
    states = {
        x["state"] if x["state"] in ("expired", "unknown") else "connected"
        for x in entries
    }
    status = (
        "disconnected"
        if not entries
        else (next(iter(states)) if len(states) == 1 else "mixed")
    )
    return dict(
        status=status,
        count=len(entries),
        readable_count=sum(entry["readable"] for entry in entries),
        connections=entries,
        mail_card=card,
        providers={
            p: configured(p, user.pk) for p in providers.CONFIG if not provider or p == provider
        },
        checked_at=timezone.now().isoformat(),
    )
