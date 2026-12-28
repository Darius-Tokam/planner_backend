"""Database races between a web decision and a phone decision for the same card."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connections, connection
from django.test import TransactionTestCase
from django.utils import timezone

from core.models import Task
from .analysis import Fact, fingerprint
from .models import Connection, Receipt, Work
from .planning import new_proposal, decide
from .providers import Problem
from .tests import sample
from .views import Decision


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class MailDecisionRaceTests(TransactionTestCase):
    def race(self, same_key):
        user = User.objects.create_user("two-devices")
        user.profile.ai_consent_at = timezone.now()
        user.profile.save()
        box = Connection.objects.create(
            user=user,
            provider="gmail",
            identity="fixture",
            state="active",
            consent_at=timezone.now(),
        )
        day = (timezone.localdate() + timedelta(days=14)).isoformat()
        msg = sample("Remettre le dossier le " + day)
        job = Work.objects.create(
            box=box,
            version=1,
            ref="m",
            fingerprint=fingerprint(msg),
            state="done",
            sender=msg["sender"],
            folder="inbox",
        )
        p = new_proposal(
            job,
            Fact(
                title="Dossier",
                kind="task",
                date=day,
                quote=msg["text"],
                intent="confirmed",
            ),
            True,
        )
        gate = Barrier(2)
        key = uuid4()

        class Reader:
            def __init__(self, box):
                pass

            def message(self, ref):
                gate.wait(timeout=12)
                return msg

        def submit(_):
            try:
                cmd = Decision.model_validate(
                    dict(
                        items=[dict(id=p.pk, revision=p.revision)],
                        action="accept",
                        key=key if same_key else uuid4(),
                    )
                )
                return decide(User.objects.get(pk=user.pk), cmd)["changed"]
            except Problem as exc:
                return exc.status
            finally:
                connections.close_all()

        with (
            patch("courriels.planning.Reader", Reader),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(submit, range(2)))
        self.assertEqual(Task.objects.filter(user=user, title="Dossier").count(), 1)
        self.assertEqual(Receipt.objects.filter(user=user).count(), 1)
        self.assertCountEqual(results, [1, 1] if same_key else [1, 409])

    def test_simultaneous_replay_returns_one_receipt(self):
        self.race(True)

    def test_simultaneous_distinct_approvals_create_once(self):
        self.race(False)
