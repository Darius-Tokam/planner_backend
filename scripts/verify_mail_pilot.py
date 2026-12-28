"""Run on synthetic data only. No mailbox credentials are needed."""

import sys

if (
    __name__ != "__main__"
    or len(sys.argv) not in (2, 3)
    or sys.argv[1] != "--live-models"
):
    raise SystemExit("Use --live-models to send the fixtures to OpenAI (billable).")
from _mail_database import local_database

local_database()
from django.db import connections
import os
from courriels.models import Connection, Proposal
from django.contrib.auth.models import User
from django.utils import timezone
from django.conf import settings

assert "courriels.sqlite3" in str(settings.DATABASES["default"]["NAME"])
u, _ = User.objects.get_or_create(username="test-courriels")
p = u.profile
p.ai_consent_at = timezone.now()
p.is_anonymous = False
p.onboarding_completed = True
p.save()
opts = dict(
    exclude=[],
    folders=["inbox"],
    documents=False,
    days=30,
    context="studies",
    auto=False,
    summary="08:00",
    quiet_start="22:00",
    quiet_end="07:00",
    delay=3,
    details=False,
)
b, _ = Connection.objects.get_or_create(
    provider="gmail",
    identity="sim",
    user=u,
    defaults=dict(
        address="classe@example.invalid",
        credential="fake",
        options=opts,
        state="active",
        consent_at=timezone.now(),
    ),
)
import base64
from unittest.mock import patch
from courriels.worker import tick
from rest_framework.test import APIClient
from core.models import ScheduledBlock, Reminder, Task
from uuid import uuid4
from datetime import timedelta

pday = (timezone.localdate() + timedelta(days=15)).isoformat()
when = timezone.now()
gmail = (
    "Votre examen de français est confirmé le "
    + pday
    + " de 13:00 à 15:00 (heure du Québec)."
)
outlook = "Your assignment 'Project notes' is due on " + pday + "."
second = Connection.objects.create(
    provider="outlook",
    identity="pilot",
    user=u,
    address="me@example.invalid",
    credential="stub",
    options=opts,
    state="active",
    consent_at=timezone.now(),
)
when = timezone.now()


def fake(method, url, token=None, params=None, **kwargs):
    assert method == "GET"
    if url.endswith("/profile"):
        return dict(historyId="1")
    if url.endswith("/messages"):
        return dict(messages=[dict(id="m")])
    if url.endswith("/history"):
        return dict(historyId="2", history=[])
    if url.endswith("/messages/delta"):
        return {
            "value": [dict(id="o")],
            "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/delta",
        }
    if url.endswith("/mailFolders/inbox"):
        return dict(id="folder")
    if "googleapis.com" in url:
        if params["format"] == "metadata":
            return dict(
                labelIds=["INBOX"],
                threadId="test",
                internalDate=str(int(when.timestamp() * 1000)),
                payload=dict(headers=[dict(name="From", value="ecole@example.test")]),
            )
        return dict(
            labelIds=["INBOX"],
            payload=dict(
                mimeType="text/plain",
                body=dict(data=base64.urlsafe_b64encode(gmail.encode()).decode()),
            ),
        )
    return {
        "from": {"emailAddress": dict(address="ecole@example.test")},
        "parentFolderId": "folder",
        "sentDateTime": when.isoformat(),
        "uniqueBody": dict(content=outlook),
    }


def simulate(fn):
    with (
        patch("courriels.providers.api", side_effect=fake),
        patch("courriels.providers.access", return_value="stub"),
        patch("courriels.worker.subscribe"),
        patch("courriels.worker.send_visible", return_value=0),
    ):
        return fn()


simulate(tick)
print(list(Connection.objects.values_list("provider", "error")))
items = [
    p for p in Proposal.objects.filter(state="pending") if not p.facts.get("suggestion")
]
assert len(items) == 2, [(i.facts["kind"], i.note) for i in items]
assert {i.facts["kind"] for i in items} == {"task", "event"}
assert all(i.facts["date"] == pday for i in items)
assert not Task.objects.exists()
print("Two providers simulated, two facts extracted by the real model")

from services.agent_v2.agent import PlannerAgentV2
from services.agent_runtime.admission import admit
from services.agent_runtime.store import digest
from services.agent_runtime.workflow import configure_agent, run_invocation
from core.models import Conversation
from dbos import DBOS, SetWorkflowID
import asyncio

question = "Quels engagements provenant de mes courriels dois-je vérifier ? Donne-moi le titre et la date de chaque élément sans rien modifier."
assert settings.OPENAI_API_KEY and settings.LLM_PROVIDER == "openai"


def v2():
    c = Conversation.objects.create(user=u, engine_version="v2")
    events = list(
        PlannerAgentV2(u).process_message_stream(u, question, conversation_id=c.pk)
    )
    last = [r for r in events if r.get("type") == "done"][-1]
    print("V2", last.get("response", "")[:230])
    assert all(
        word in last.get("response", "").casefold() for word in ("examen", "project")
    )


async def invoke(pk):
    with SetWorkflowID("qa" + str(pk)):
        return await run_invocation(str(pk))


def v3():
    c = Conversation.objects.create(user=u, engine_version="v3")
    run = admit(u, c.pk, uuid4(), question, digest(question))
    name = "mail-qa"
    DBOS(
        config={
            "name": name,
            "system_database_url": os.environ["DATABASE_URL"].replace(
                "courriels.sqlite3", "workflow.sqlite3"
            ),
            "enable_otlp": False,
            "application_version": name,
            "executor_id": name,
            "log_level": "ERROR",
        }
    )
    configure_agent()
    DBOS.launch()
    try:
        result = asyncio.run(invoke(run.invocations.order_by("-number").first().pk))
        print(
            "V3",
            result["status"],
            str(result.get("message"))[:230],
            list(run.operations.values_list("tool", flat=True)),
        )
        assert result["status"] == "completed" and all(
            word in str(result.get("message")).casefold()
            for word in ("examen", "project")
        )
    finally:
        DBOS.destroy()


fail = 0
for engine in [v2, v3]:
    try:
        n = Task.objects.filter(user=u).count()
        engine()
        assert Task.objects.filter(user=u).count() == n
    except Exception as e:
        import traceback

        print(
            "failure",
            engine.__name__,
            type(e).__name__,
            [(x.name, x.lineno) for x in traceback.extract_tb(e.__traceback__)[-6:]],
        )
        fail += 1

assert fail == 0
client = APIClient(HTTP_HOST="localhost")
client.force_authenticate(u)


def decide(action):
    return dict(
        items=[dict(id=str(i.pk), revision=i.revision) for i in items],
        key=str(uuid4()),
        action=action,
    )


def submit(cmd):
    res = simulate(
        lambda: client.post("/api/mail/proposals/decision/", cmd, format="json")
    )
    assert res.status_code == 200, res.json()
    return res.json()


accept = decide("accept")
assert submit(accept) == submit(accept)
assert Task.objects.count() == 2 and ScheduledBlock.objects.count() == 1
assert (
    ScheduledBlock.objects.get().start_time.hour == 13
    and ScheduledBlock.objects.get().end_time.hour == 15
)
assert (
    client.get("/api/mail/connections/").json()["count"]
    == Proposal.objects.filter(state="pending").count()
)
for i in items:
    i.refresh_from_db()
submit(decide("undo"))
assert (
    not Task.objects.exists()
    and not Reminder.objects.exists()
    and not ScheduledBlock.objects.exists()
)
print("PASS: batch committed, retry idempotent, inbox empty, undo verified")
connections.close_all()
