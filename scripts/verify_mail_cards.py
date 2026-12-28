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
from courriels.models import Connection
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

from services.agent_v2.agent import PlannerAgentV2
from services.agent_runtime.admission import admit
from services.agent_runtime.store import digest
from services.agent_runtime.workflow import configure_agent, run_invocation
from core.models import Conversation, ConversationMessage, Task
from dbos import DBOS, SetWorkflowID
from unittest.mock import patch
from uuid import uuid4
from courriels.providers import seal
import asyncio


async def invoke(pk):
    with SetWorkflowID("check" + str(pk)):
        return await run_invocation(str(pk))


def check(engine, c, question, expected, provider="gmail"):
    if engine == "v2":
        events = list(
            PlannerAgentV2(u).process_message_stream(u, question, conversation_id=c.pk)
        )
        done = [x for x in events if x["type"] == "done"][-1]
        card = done.get("mail_card")
        message = done.get("response")
    else:
        run = admit(u, c.pk, uuid4(), question, digest(question))
        result = loop.run_until_complete(invoke(run.invocations.order_by("-number").first().pk))
        message = result.get("message")
        card = next(
            (
                e.data["mail_card"]
                for e in run.events.filter(kind="tool_result").order_by("-seq")
                if e.data.get("mail_card")
            ),
            None,
        )
    stored = (
        ConversationMessage.objects.filter(conversation=c, role="assistant")
        .order_by("-pk")
        .first()
    )
    print(engine, expected, card, str(message)[:310], flush=True)
    assert message and stored.metadata.get("mail_card") == card
    if expected == "social":
        assert not card
    else:
        assert (
            card
            and card["kind"] == "connections"
            and card.get("provider", provider) == provider
        )
    assert not Task.objects.exists()


name = "card-check"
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
loop = asyncio.new_event_loop()
failed = []
try:
    with (
        patch.dict(
            os.environ,
            MAIL_GMAIL_CLIENT_ID="fake",
            MAIL_GMAIL_CLIENT_SECRET="fake",
            MAIL_OUTLOOK_CLIENT_ID="fake",
            MAIL_OUTLOOK_CLIENT_SECRET="fake",
            MAIL_PUBLIC_URL="https://example.test/api/mail",
        ),
        patch("courriels.providers.access", return_value="fake"),
    ):
        for engine in ("v2", "v3"):
            c = Conversation.objects.create(user=u, engine_version=engine)
            for state, question in [
                ("social", "Bonjour, comment vas-tu ?"),
                (
                    "disconnected",
                    "Je veux connecter Gmail à Planner. Peux-tu me montrer comment faire ?",
                ),
                ("setup", "J’ai terminé l’autorisation. Mon Gmail est-il relié ?"),
                (
                    "active",
                    "Est-ce que la surveillance de ma boîte Gmail est active maintenant ?",
                ),
                ("expired", "L’accès à Gmail fonctionne encore ?"),
                (
                    "removed",
                    "Et maintenant, est-ce que ma boîte Gmail est toujours connectée ?",
                ),
                ("outlook", "Je voudrais plutôt relier mon Outlook."),
            ]:
                if state == "setup":
                    b = Connection.objects.create(
                        user=u,
                        provider="gmail",
                        identity="sim",
                        address="classe@example.invalid",
                        credential=seal("fake"),
                        state=state,
                        options=opts,
                    )
                elif state in ("active", "expired"):
                    b.state = state
                    b.consent_at = timezone.now()
                    b.save()
                elif state == "removed":
                    b.delete()
                try:
                    check(
                        engine,
                        c,
                        question,
                        state,
                        "outlook" if state == "outlook" else "gmail",
                    )
                except Exception as exc:
                    failed.append((engine, state, type(exc).__name__))
finally:
    loop.close()
    DBOS.destroy()
    connections.close_all()
print("Remaining", failed)
assert not failed
