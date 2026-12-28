"""Opt-in with real extraction models and invented messages. No mailbox access."""

import sys
from datetime import timedelta
from unittest.mock import patch

if (
    __name__ != "__main__"
    or sys.argv[1:2] != ["--live-models"]
    or len(sys.argv) not in (2, 3)
):
    raise SystemExit(
        "Run with --live-models to analyze synthetic samples via OpenAI (billable)."
    )

from _mail_database import local_database

local_database()

from django.conf import settings
from django.contrib.auth.models import User
from django.utils import timezone

from core.models import AgentRun, Conversation, Reminder, ScheduledBlock, Task
from courriels.models import Connection, Usage
from courriels.worker import tick
from services.agent_runtime.tools import execute_call

if not settings.OPENAI_API_KEY:
    raise SystemExit("Configure OPENAI_API_KEY_FILE for this test.")

user = User.objects.create_user("mail-v3")
user.profile.ai_consent_at = timezone.now()
user.profile.is_anonymous = False
user.profile.save()
box = Connection.objects.create(
    provider="gmail",
    user=user,
    identity="fixture",
    state="import",
    consent_at=timezone.now(),
    address="test@example.invalid",
    credential="fixture",
    options=dict(
        folders=["inbox"],
        documents=False,
        days=30,
        exclude=[],
        auto=False,
        details=False,
        delay=3,
        quiet_start="22:00",
        quiet_end="07:00",
        summary="08:00",
    ),
)
run = AgentRun.objects.create(
    user=user,
    conversation=Conversation.objects.create(user=user, engine_version="v3"),
    payload_hash="fixture",
)
today = timezone.localdate()
past, due, news, meeting = [
    (today + timedelta(days=d)).isoformat() for d in (-2, 7, 8, 12)
]
messages = {
    "announcement": f"Le catalogue sera publié le {news}. Aucune intervention de votre part.",
    "obligations": (
        "Bulletin de rentrée\n"
        f"Tu dois remettre ta fiche au plus tard le {past}.\n"
        f"Tu dois déposer ton portfolio au plus tard le {due}.\n"
        f"En résumé, remise du portfolio le {due}."
    ),
}
arrival = "appointment"


class Inbox:
    gmail = True

    def __init__(self, connection):
        self.box = connection

    def changes(self, cursor):
        return list(messages), {"history": "fixture"}, True

    def message(self, ref):
        return dict(
            sender="college@example.invalid",
            folder="inbox",
            thread=ref,
            sent=received if ref == arrival else box.since - timedelta(days=3),
            text=messages[ref],
            files=[],
        )


def sync():
    box.due = timezone.now()
    box.save(update_fields=["state", "due"])
    with (
        patch("courriels.worker.subscribe"),
        patch("courriels.worker.send_visible", return_value=0),
    ):
        tick(factory=Inbox)
    box.refresh_from_db()
    assert not box.error, box.error
    assert box.jobs.filter(state="done").count() == len(messages)
    assert not any(model.objects.exists() for model in (Task, Reminder, ScheduledBlock))


def upcoming(call):
    result = execute_call(run.pk, call, "search_mail", {"period": "upcoming"})
    assert result["success"] and not result["data"]["partial"], result.get("cause")
    return [(row["date"], row["kind"]) for row in result["data"]["results"]]


sync()
assert box.state == "review"
rows = [(p.state, p.facts["date"]) for p in box.proposals.all()]
assert sorted(rows) == [("past", past), ("pending", due)], rows
assert all(p.facts["date"] in p.proof for p in box.proposals.all())
assert upcoming("first") == [(due, "task")]
print(
    "Fresh import: past archived, one future deadline, no duplicate or informational task."
)
usage = list(Usage.objects.values_list("bucket", "measured", "unknown"))
assert usage and usage[0][1] > 0
sync()
assert list(Usage.objects.values_list("bucket", "measured", "unknown")) == usage
assert box.proposals.count() == 2
print("Unchanged import: no new usage or proposals.")
box.state = "active"
received = timezone.now()
messages[arrival] = (
    f"Your individual interview is confirmed for {meeting} from 10:00 to 11:00 Toronto time."
)
sync()
assert upcoming("arrival") == [(due, "task"), (meeting, "event")]
assert box.proposals.get(job__ref=arrival).facts["start"] == "10:00"
assert not box.jobs.get(ref=arrival).historical
assert Usage.objects.filter(bucket="monitor", measured__gt=0).exists()
print("Simulated arrival: appointment proposed, no direct calendar writes.")
