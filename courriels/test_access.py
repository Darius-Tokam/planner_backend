import os
from unittest.mock import patch

from core.models import AgentRun, Conversation, Task
from services.agent.tools import TOOL_MAP
from services.agent_runtime import store
from services.agent_runtime.tools import execute_call

from . import tests as fixtures
from .models import Connection
from .providers import Problem


class AccessTests(fixtures.TestCase):
    setUp = fixtures.MailTests.setUp
    job_for = fixtures.MailTests.job_for
    post = fixtures.MailTests.post

    def status(self, **args):
        return TOOL_MAP["list_mail_connections"].execute(self.u, **args).data

    def test_development_callbacks_are_loopback_only(self):
        from .providers import config

        with (
            self.settings(DEBUG=True),
            patch.dict(os.environ, MAIL_PUBLIC_URL="http://localhost:8000/api/mail"),
        ):
            self.assertEqual(
                config("gmail")["redirect_uri"],
                "http://localhost:8000/api/mail/oauth/gmail/",
            )
            with self.settings(DEBUG=False), self.assertRaises(Problem):
                config("gmail")
            for url in (
                "http://localhost.evil.test:8000/api/mail",
                "https://user:pass@example.test",
                "https://example.test?key=bad",
            ):
                with (
                    patch.dict(os.environ, MAIL_PUBLIC_URL=url),
                    self.assertRaises(Problem),
                ):
                    config("gmail")

    def test_active_setup_import_review_and_disconnected(self):
        for state in ("active", "review", "setup", "import", "expired"):
            Connection.objects.filter(pk=self.box.pk).update(state=state)
            data = self.status(provider="gmail")
            self.assertEqual(data["connections"][0]["state"], state)
            self.assertEqual(data["connections"][0]["connected"], state != "expired")
            self.assertEqual(
                data["mail_card"], {"kind": "connections", "provider": "gmail"}
            )
            self.assertEqual(self.status(provider="outlook")["status"], "disconnected")
        with patch("courriels.views.revoke", return_value=True):
            self.assertEqual(
                self.post(
                    f"connections/{self.box.pk}/disconnect",
                    {"confirm": True, "version": 1},
                ).status_code,
                200,
            )
        updated = self.status()
        self.assertEqual(updated["status"], "disconnected")
        self.assertEqual(updated["connections"], [])
        self.assertNotIn(self.box.address, str(updated))

    def test_revoked_and_transient_are_distinct(self):
        for code, expected in [(503, "unknown"), (401, "expired")]:
            with patch(
                "courriels.providers.access",
                side_effect=Problem("Accès indisponible", code),
            ):
                data = self.status(verify=True)
            self.assertEqual(data["status"], expected)
            self.box.refresh_from_db()
            self.assertEqual(self.box.state, "active" if code == 503 else "expired")
        self.assertEqual(self.box.options["resume"], "active")
        self.assertFalse(self.status()["connections"][0]["connected"])

    def test_suspended_and_foreign_accounts(self):
        self.assertEqual(
            TOOL_MAP["list_mail_connections"].execute(self.other).data["status"],
            "disconnected",
        )
        self.u.profile.ai_consent_at = None
        self.u.profile.save()
        self.assertNotIn(self.box.address, str(self.status()))
        self.assertEqual(self.status()["status"], "consent_required")

    def test_runtime_card_public_projection_and_history(self):
        c = Conversation.objects.create(user=self.u, engine_version="v3")
        run = AgentRun.objects.create(user=self.u, conversation=c, payload_hash="qa")
        result = execute_call(
            run.pk, "c1", "list_mail_connections", {"provider": "gmail"}
        )
        card = {"kind": "connections", "provider": "gmail"}
        self.assertEqual(store.public_card(result)["mail_card"], card)
        self.assertEqual(store.history_metadata(run)["mail_card"], card)
        self.assertEqual(run.events.get(kind="tool_result").data["mail_card"], card)
        self.assertNotIn(self.box.address, str(store.history_metadata(run)))
        self.assertNotIn(self.box.credential, str(store.public_card(result)))

    def test_rule_card_requires_explicit_approval_and_valid_source(self):
        p = fixtures.new_proposal(self.job, self.fact, True)
        simulate = TOOL_MAP["preview_mail_rule"].execute
        result = simulate(
            self.u,
            proposal_id=str(p.pk),
            effect="prefer",
            label="Privilégier les matins",
            expires=self.day,
        )
        self.assertTrue(result.success)
        card = result.data["mail_card"]
        self.assertEqual(card["kind"], "rule")
        self.assertEqual(card["revision"], p.revision)
        self.assertEqual(card["rule"]["expires"], self.day)
        self.assertNotIn(self.job.sender, str(card))
        denied = simulate(self.other, proposal_id=str(p.pk), effect="ignore")
        self.assertFalse(denied.success)
        self.assertEqual(denied.cause, "box_unavailable")
        self.assertEqual(denied.data["mail_card"]["kind"], "connections")
        self.assertNotIn(str(p.pk), str(denied.data))
        Connection.objects.create(
            user=self.other,
            provider="gmail",
            address="other@example.test",
            identity="other",
            state="active",
            consent_at=self.box.consent_at,
        )
        denied = simulate(self.other, proposal_id=str(p.pk), effect="ignore")
        self.assertFalse(denied.success)
        self.assertEqual(denied.cause, "not_found")
        for args in [
            {"effect": "role"},
            {"effect": "allow"},
            {"effect": "ignore", "expires": "2000-01-01"},
        ]:
            self.assertFalse(simulate(self.u, proposal_id=str(p.pk), **args).success)
        self.assertFalse(self.box.rules.exists())

    def test_no_results_does_not_mean_no_connection(self):
        result = TOOL_MAP["search_mail"].execute(self.u, query="absent")
        self.assertEqual(result.data["results"], [])
        self.assertEqual(result.data["status"], "connected")
        self.assertEqual(result.data["mail_card"]["kind"], "proposals")
        self.box.state = "expired"
        self.box.save()
        result = TOOL_MAP["list_mail_proposals"].execute(self.u)
        self.assertEqual(result.data["mail_card"]["kind"], "connections")
        self.assertFalse(Task.objects.exists())
