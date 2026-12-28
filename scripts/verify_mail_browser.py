"""Offline, local browser run. Build the sibling frontend with VITE_API_URL=/api first."""

import sys
from pathlib import Path

if __name__ != "__main__" or len(sys.argv) not in (2, 3):
    raise SystemExit("Pass a path to a Vite build.")
bundle = Path(sys.argv[1]).resolve()
if not (bundle / "index.html").exists():
    raise SystemExit("UI bundle not found.")
from _mail_database import local_database

local_database()
from courriels.models import Work, Connection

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
j, _ = Work.objects.get_or_create(box=b, ref="test", version=1)


def sample(text):
    return dict(
        text=text,
        sender="cours@example.invalid",
        folder="inbox",
        thread="sim",
        files=[],
        sent=timezone.now(),
    )


import os
import threading
import subprocess
from pathlib import Path
from wsgiref.simple_server import make_server, WSGIRequestHandler
from django.core.wsgi import get_wsgi_application
from rest_framework_simplejwt.tokens import RefreshToken
from courriels.analysis import Fact, fingerprint
from courriels.planning import new_proposal
from courriels.tests import MockReader
import courriels.planning as planning

planning.Reader = MockReader
today = timezone.localdate()
MockReader.messages = {}
for i in range(6):
    day = (today + timezone.timedelta(days=30 + i)).isoformat()
    text = f"Votre examen de français aura lieu le {day} de 13 h à 15 h."
    msg = sample(text)
    ref = "exam" + str(i)
    MockReader.messages[ref] = msg
    row, _ = Work.objects.update_or_create(
        box=b,
        version=1,
        ref=ref,
        defaults=dict(
            sender=msg["sender"],
            sent_at=msg["sent"],
            folder="inbox",
            state="done",
            fingerprint=fingerprint(msg),
        ),
    )
    if not row.proposals.filter(state="pending").exists():
        new_proposal(
            row,
            Fact(
                title="Examen de français " + str(i + 1),
                kind="event",
                intent="confirmed",
                date=day,
                start="13:00",
                end="15:00",
                quote=text,
            ),
            True,
        )


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


token = RefreshToken.for_user(u)
server = make_server("127.0.0.1", 56348, get_wsgi_application(), handler_class=Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("verify_mail_browser.cjs"))],
        cwd="../day-wise-bot",
        env={
            **os.environ,
            "MAIL_BROWSER_BUILD": str(bundle),
            "QA_ACCESS": str(token.access_token),
            "QA_REFRESH": str(token),
        },
        timeout=140,
    )
    raise SystemExit(result.returncode)
finally:
    server.shutdown()
