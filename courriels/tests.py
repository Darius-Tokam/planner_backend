import json
import os
import uuid
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import AgentRun, Conversation, Reminder, ScheduledBlock, Task

from .analysis import Extraction, Fact, Safety, analyze, fingerprint, infer
from .models import Connection, Proposal, Rule, Usage, Work
from .planning import new_proposal
from .providers import Problem, Reader, begin, finish, safe_link, seal
from .worker import tick


def sample(text):
    return dict(
        sender="ecole@example.test",
        folder="inbox",
        sent=timezone.now(),
        text=text,
        files=[],
        thread="abc",
    )


class MockReader:
    def __init__(self, box):
        self.box = box
        self.gmail = True

    def changes(self, cursor):
        return ["m1"], {"history": "1"}, True

    def message(self, ref):
        return self.messages[ref]


@override_settings(OPENAI_API_KEY="local-test")
class MailTests(TestCase):
    def setUp(self):
        self.env = patch.dict(
            os.environ,
            dict(
                MAIL_GMAIL_CLIENT_ID="test",
                MAIL_GMAIL_CLIENT_SECRET="hidden",
                MAIL_ENCRYPTION_KEY=Fernet.generate_key().decode(),
                MAIL_PUBLIC_URL="https://example.test/api/mail",
                MAIL_GMAIL_TOPIC="",
                MAIL_ENABLE_AUTO="0",
            ),
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.u = User.objects.create_user("mail")
        self.u.profile.ai_consent_at = timezone.now()
        self.u.profile.save()
        self.other = User.objects.create_user("another")
        self.other.profile.ai_consent_at = timezone.now()
        self.other.profile.save()
        self.api = APIClient()
        self.api.force_authenticate(self.u)
        self.box = Connection.objects.create(
            user=self.u,
            identity="test",
            provider="gmail",
            address="test@example.test",
            credential=seal("refresh"),
            consent_at=timezone.now(),
            state="active",
            options=dict(
                folders=["inbox"],
                documents=False,
                days=30,
                summary="08:00",
                quiet_start="22:00",
                quiet_end="07:00",
                details=False,
                exclude=[],
                auto=True,
                delay=3,
            ),
        )
        self.day = (timezone.localdate() + timedelta(days=9)).isoformat()
        self.fact = Fact(
            kind="task",
            title="Travail",
            date=self.day,
            intent="confirmed",
            quote=f"Remettre le {self.day}",
        )
        self.job = self.job_for("m1")
        reader = patch("courriels.planning.Reader", MockReader)
        reader.start()
        self.addCleanup(reader.stop)

    def job_for(self, ref):
        msg = sample(self.fact.quote)
        if ref == "m1":
            MockReader.messages = {}
        MockReader.messages[ref] = msg
        return Work.objects.create(
            box=self.box,
            ref=ref,
            version=1,
            sender=msg["sender"],
            sent_at=msg["sent"],
            folder="inbox",
            fingerprint=fingerprint(msg),
            state="done",
        )

    def post(self, path, data):
        return self.api.post("/api/mail/" + path + "/", data, format="json")

    def cmd(self, *ps, action="accept", **kw):
        return dict(
            items=[dict(id=str(p.pk), revision=p.revision) for p in ps],
            key=str(uuid.uuid4()),
            action=action,
            **kw,
        )

    def send(self, cmd, status=200):
        response = self.post("proposals/decision", cmd)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def test_notification_settings_do_not_reset_receipts_rules_or_cursor(self):
        p = new_proposal(self.job, self.fact, True)
        self.send(self.cmd(p))
        self.box.cursor = {"history": "42"}
        self.box.save()
        Rule.objects.create(
            box=self.box,
            sender=self.job.sender,
            kind="task",
            effect="prefer",
            label="Soir",
        )
        opts = {**self.box.options, "summary": "09:30", "consent": True}
        del opts["auto"]
        response = self.post(
            f"connections/{self.box.pk}/setup", dict(version=1, options=opts)
        )
        self.assertEqual(response.json().get("retained"), True, response.content)
        self.box.refresh_from_db()
        self.assertEqual(
            (self.box.state, self.box.options["summary"], self.box.cursor["history"]),
            ("active", "09:30", "42"),
        )
        self.assertTrue(self.box.rules.exists())
        p.refresh_from_db()
        self.send(self.cmd(p, action="undo"))
        self.assertFalse(Task.objects.exists())

    def test_only_repeated_manual_decisions_propose_rules_without_activation(self):
        from .views import rule_suggestions

        with patch.dict(os.environ, MAIL_ENABLE_AUTO="1"):
            for i in range(3):
                job = self.job_for("decision" + str(i))
                p = new_proposal(
                    job, self.fact.model_copy(update={"title": f"Dossier {i}"}), True
                )
                self.assertFalse(rule_suggestions(self.box))
                self.send(self.cmd(p))
            self.assertEqual(rule_suggestions(self.box)[0]["effect"], "allow")
            self.assertFalse(Rule.objects.exists())
            other = Connection.objects.create(
                user=self.other, provider="gmail", identity="z", state="active"
            )
            self.assertFalse(rule_suggestions(other))
            p.refresh_from_db()
            self.send(self.cmd(p, action="undo"))
            self.assertFalse(rule_suggestions(self.box))

    def test_task_replay_proof_and_undo(self):
        p = new_proposal(self.job, self.fact, True)
        cmd = self.cmd(p)
        self.send(cmd)
        self.send(cmd)
        self.assertEqual(Task.objects.count(), 1)
        self.assertIsNone(Task.objects.get().alert_at)
        self.send(self.cmd(p), 409)
        p.refresh_from_db()
        self.send(self.cmd(p, action="undo"))
        self.assertFalse(Task.objects.exists())

    def test_user_edit_protected(self):
        p = new_proposal(self.job, self.fact, True)
        self.send(self.cmd(p))
        p.refresh_from_db()
        Task.objects.update(title="Ma correction")
        self.send(self.cmd(p, action="undo"), 409)
        self.assertEqual(Task.objects.get().title, "Ma correction")

    def test_changed_proof_and_account_boundaries(self):
        p = new_proposal(self.job, self.fact, True)
        MockReader.messages["m1"]["text"] = "Horaire corrigé"
        self.send(self.cmd(p), 409)
        self.api.force_authenticate(self.other)
        self.send(self.cmd(p), 404)
        self.assertEqual(self.api.get("/api/mail/proposals/").json()["count"], 0)
        self.assertEqual(
            self.post(
                f"connections/{self.box.pk}/disconnect", dict(confirm=True, version=1)
            ).status_code,
            404,
        )
        self.assertFalse(Task.objects.exists())

    def test_event_change_and_undo(self):
        fact = self.fact.model_copy(
            update=dict(kind="event", start="13:00", end="14:00")
        )
        p = new_proposal(self.job, fact, True)
        self.send(self.cmd(p))
        q = new_proposal(
            self.job_for("m2"),
            fact.model_copy(update=dict(intent="change", start="15:00", end="16:00")),
            True,
        )
        self.send(self.cmd(q))
        self.assertEqual(ScheduledBlock.objects.get().start_time.hour, 15)
        q.refresh_from_db()
        self.send(self.cmd(q, action="undo"))
        self.assertEqual(ScheduledBlock.objects.get().start_time.hour, 13)

    def test_reminder_and_timed_task(self):
        a = new_proposal(
            self.job, self.fact.model_copy(update=dict(start="17:00")), False
        )
        b = new_proposal(
            self.job,
            self.fact.model_copy(
                update=dict(title="Rappel", kind="reminder", start="15:00")
            ),
            False,
        )
        self.send(self.cmd(a, b))
        self.assertEqual(timezone.localtime(Task.objects.get().alert_at).hour, 17)
        self.assertEqual(timezone.localtime(Reminder.objects.get().due_at).hour, 15)
        a.refresh_from_db()
        b.refresh_from_db()
        self.send(self.cmd(a, b, action="undo"))
        self.assertEqual(Reminder.objects.get().status, "cancelled")

    def test_missing_time_edit_ambiguous_stale_revision(self):
        p = new_proposal(
            self.job, self.fact.model_copy(update=dict(kind="event")), True
        )
        self.send(self.cmd(p), 409)
        self.send(self.cmd(p, action="edit", edit=dict(start="13:30", end="15:00")))
        self.send(self.cmd(p), 409)
        p.refresh_from_db()
        self.send(self.cmd(p))
        self.assertEqual(ScheduledBlock.objects.count(), 1)

    def test_conflict_rolls_back_whole_batch(self):
        fact = self.fact.model_copy(
            update=dict(kind="event", start="13:00", end="14:00")
        )
        a = new_proposal(self.job, fact, False)
        b = new_proposal(
            self.job, fact.model_copy(update=dict(title="Déjeuner")), False
        )
        self.send(self.cmd(a, b), 409)
        self.assertFalse(ScheduledBlock.objects.exists())
        self.assertFalse(Task.objects.exists())
        self.assertEqual(Proposal.objects.filter(state="pending").count(), 2)

    def test_initial_requires_review_and_replay_is_safe(self):
        self.job.delete()
        self.box.since = timezone.now() + timedelta(seconds=2)
        self.box.state = "import"
        self.box.save()
        with patch("courriels.worker.analyze", return_value=[self.fact]):
            tick(MockReader)
            self.box.refresh_from_db()
            self.assertEqual(self.box.state, "review")
            self.assertTrue(Work.objects.get().historical)
            self.assertFalse(Task.objects.exists())
            self.post(
                f"connections/{self.box.pk}/activate", dict(version=1, auto=False)
            )
            tick(MockReader)
            self.assertEqual(Proposal.objects.count(), 1)
        self.assertEqual(self.api.get("/api/mail/connections/").json()["count"], 1)

    def test_autonomy_requires_live_flag_consent_rule_and_no_history(self):
        Rule.objects.create(
            box=self.box, sender=self.job.sender, kind="task", effect="allow"
        )
        p = new_proposal(self.job, self.fact, True)
        self.assertEqual(p.state, "pending")
        p.delete()
        with patch.dict(os.environ, MAIL_ENABLE_AUTO="1"):
            self.job.historical = True
            p = new_proposal(self.job, self.fact, True, source_ok=True)
            self.assertEqual(p.state, "pending")
            p.delete()
            self.job.historical = False
            p = new_proposal(self.job, self.fact, True, source_ok=True)
            self.assertEqual(p.state, "applied")
            self.assertTrue(p.receipt["automatic"])

    def test_disconnect_retains_only_planning(self):
        p = new_proposal(self.job, self.fact, True)
        self.send(self.cmd(p))
        with patch("courriels.views.revoke", return_value=True):
            res = self.post(
                f"connections/{self.box.pk}/disconnect", dict(version=1, confirm=True)
            )
            self.assertEqual(res.status_code, 200)
        self.assertFalse(Connection.objects.exists())
        self.assertFalse(Proposal.objects.exists())
        self.assertTrue(Task.objects.exists())

    def test_oauth_pkce_once_only_and_encrypted(self):
        url = begin(self.u, "gmail")
        values = parse_qs(urlsplit(url).query)
        self.assertEqual(values["code_challenge_method"], ["S256"])
        self.assertNotIn("hidden", url)
        with patch(
            "courriels.providers.api",
            side_effect=[
                dict(access_token="access", refresh_token="sensitive"),
                dict(emailAddress="new@example.test"),
            ],
        ):
            box = finish("gmail", values["state"][0], "stub")
            self.assertNotIn("sensitive", box.credential)
            with self.assertRaises(Problem):
                finish("gmail", values["state"][0], "stub")

    def test_gmail_pilot_matches_chat_and_profile_and_blocks_other_accounts(self):
        from .access import describe
        from .providers import access

        with patch.dict(os.environ, MAIL_GMAIL_PILOT_IDS=str(self.other.pk)):
            self.assertFalse(self.api.get("/api/mail/connections/").json()["providers"]["gmail"])
            self.assertFalse(describe(self.u)["providers"]["gmail"])
            self.assertFalse(describe(self.u)["connections"])
            self.assertEqual(self.post("connections/start", {"provider": "gmail"}).status_code, 403)
            with patch("courriels.providers.api") as remote:
                with self.assertRaises(Problem):
                    access(self.box)
                remote.assert_not_called()
            self.api.force_authenticate(self.other)
            self.assertTrue(self.api.get("/api/mail/connections/").json()["providers"]["gmail"])
            self.assertTrue(describe(self.other)["providers"]["gmail"])
            self.assertEqual(self.post("connections/start", {"provider": "gmail"}).status_code, 200)

    def test_railway_without_pilot_is_closed_and_refusal_invalidates_oauth(self):
        from .providers import account_allowed

        with patch.dict(os.environ, RAILWAY_ENVIRONMENT_ID="production"):
            os.environ.pop("MAIL_GMAIL_PILOT_IDS", None)
            self.assertFalse(account_allowed("gmail", self.u.pk))
        state = parse_qs(urlsplit(begin(self.u, "gmail")).query)["state"][0]
        with patch("courriels.providers.api") as remote:
            with self.assertRaises(Problem):
                finish("gmail", state, "")
            with self.assertRaises(Problem):
                finish("gmail", state, "replayed")
            remote.assert_not_called()

    def test_gmail_rechecks_pilot_and_ai_consent_on_callback(self):
        with patch("courriels.providers.api") as remote:
            state = parse_qs(urlsplit(begin(self.u, "gmail")).query)["state"][0]
            with patch.dict(os.environ, MAIL_GMAIL_PILOT_IDS=""):
                with self.assertRaises(Problem):
                    finish("gmail", state, "code")
            state = parse_qs(urlsplit(begin(self.u, "gmail")).query)["state"][0]
            self.u.profile.ai_consent_at = None
            self.u.profile.save()
            with self.assertRaises(Problem):
                finish("gmail", state, "code")
            remote.assert_not_called()

    def test_mail_loop_survives_transient_errors_and_closes_its_connection(self):
        from threading import Event
        from .management.commands import sync_mail

        stop = Event()
        with (patch.object(sync_mail, "tick", side_effect=[RuntimeError("not public"), None]) as tick_mock,
              patch.object(sync_mail, "close_old_connections"),
              patch.object(sync_mail, "connections") as db,
              patch.object(stop, "wait") as wait,
              self.assertLogs(sync_mail.__name__, level="ERROR") as logs):
            wait.side_effect = lambda seconds: stop.set() if tick_mock.call_count == 2 else None
            thread = sync_mail.start_background(stop)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(tick_mock.call_count, 2)
            self.assertNotIn("not public", str(logs.output))
            db.close_all.assert_called_once()

    def test_google_exclusion_blocks_before_body(self):
        self.box.options["exclude"] = ["secret@example.test"]
        with (
            patch("courriels.providers.access", return_value="test"),
            patch.object(
                Reader,
                "get",
                return_value={
                    "labelIds": ["INBOX"],
                    "payload": {
                        "headers": [dict(name="From", value="secret@example.test")]
                    },
                },
            ) as get,
        ):
            self.assertIsNone(Reader(self.box).message("private"))
            self.assertEqual(get.call_count, 1)

    def test_outlook_graph_cursor_and_no_foreign_host(self):
        self.box.provider = "outlook"
        with (
            patch("courriels.providers.access", return_value="test"),
            patch.object(
                Reader,
                "get",
                return_value={
                    "value": [{"id": "a"}],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/delta",
                },
            ) as get,
        ):
            r = Reader(self.box)
            ids, cursor, done = r.changes({})
            self.assertTrue(done)
            self.assertEqual(ids, ["a"])
            r.changes(cursor)
            self.assertEqual(
                get.call_args.args[0], "https://graph.microsoft.com/v1.0/me/delta"
            )
        with self.assertRaises(Problem):
            safe_link("https://untrusted.invalid/v1.0/me")

    def test_out_of_scope_metadata_stops_before_text(self):
        old = self.box.since - timedelta(days=55)
        self.box.provider = "outlook"
        with (
            patch("courriels.providers.access", return_value="test"),
            patch.object(
                Reader,
                "get",
                side_effect=[
                    {"id": "folder"},
                    {
                        "parentFolderId": "folder",
                        "sentDateTime": old.isoformat(),
                        "from": {"emailAddress": {"address": "ecole@example.test"}},
                    },
                ],
            ) as calls,
        ):
            self.assertIsNone(Reader(self.box).message("old"))
            self.assertEqual(calls.call_count, 2)
        self.box.provider = "gmail"
        with (
            patch("courriels.providers.access", return_value="test"),
            patch.object(
                Reader,
                "get",
                return_value={
                    "labelIds": ["INBOX"],
                    "payload": {
                        "headers": [dict(name="From", value="ecole@example.test")]
                    },
                    "internalDate": str(int(old.timestamp() * 1000)),
                },
            ) as calls,
        ):
            self.assertIsNone(Reader(self.box).message("old"))
            self.assertEqual(calls.call_count, 1)

    def test_outlook_disconnect_drops_subscription_after_token_rotation(self):
        from .providers import revoke

        self.box.provider = "outlook"
        self.box.subscription = {"id": "sub"}
        self.box.delete()
        with (
            patch.dict(
                os.environ,
                MAIL_OUTLOOK_CLIENT_ID="stub",
                MAIL_OUTLOOK_CLIENT_SECRET="hidden",
            ),
            patch(
                "courriels.providers.api",
                side_effect=[dict(refresh_token="rotated", access_token="short"), {}],
            ) as api,
        ):
            self.assertFalse(revoke(self.box))
            self.assertEqual(api.call_args.args[0], "DELETE")

    def test_budget_isolated_and_unmeasured(self):
        with (
            patch.dict(os.environ, MAIL_IMPORT_DAILY_TOKENS="1"),
            patch("openai.OpenAI") as client,
        ):
            with self.assertRaises(Problem):
                infer(self.box, "import", "safety", Safety, {})
            client.assert_not_called()
            client.side_effect = ValueError()
            with self.assertRaises(Problem):
                infer(self.box, "monitor", "safety", Safety, {})
        self.assertGreater(Usage.objects.get(bucket="monitor").unknown, 0)

    def test_reject_unverified_quote_and_instruction(self):
        for result in (
            [Safety(risk="agent_manipulation")],
            [
                Safety(risk="normal"),
                Extraction(facts=[self.fact]),
            ],
        ):
            with (
                patch("courriels.analysis.infer", side_effect=result),
                self.assertRaises(Problem),
            ):
                analyze(self.box, self.job, sample("Texte étranger"))
        self.assertFalse(Task.objects.exists())

    def test_html_only_and_excluded_headers(self):
        from .providers import authenticated_sender

        self.assertTrue(
            authenticated_sender(
                "mx.google.com; dmarc=pass header.from=example.test;",
                self.job.sender,
                True,
            )
        )
        self.assertFalse(
            authenticated_sender(
                "spoof; dmarc=pass header.from=example.test;", self.job.sender, True
            )
        )
        from .providers import MailText

        parser = MailText()
        parser.feed(
            "<div>Seul texte</div><script>danger</script><blockquote>Ancienne date</blockquote>"
        )
        self.assertEqual("".join(parser.chunks).strip(), "Seul texte")

    def test_waiting_message_after_first_review(self):
        self.job.delete()
        self.box.state = "import"
        self.box.save()
        with (
            patch("courriels.worker.analyze", return_value=[self.fact]) as llm,
            patch("courriels.worker.send_visible", return_value=1),
        ):
            tick(MockReader)
            llm.assert_not_called()
            self.assertEqual(Work.objects.get().state, "waiting")
            self.assertEqual(
                self.post(
                    f"connections/{self.box.pk}/activate", dict(version=1, auto=False)
                ).status_code,
                200,
            )
            tick(MockReader)
            self.assertEqual(Proposal.objects.get().state, "pending")
            self.assertEqual(llm.call_count, 1)
            self.assertFalse(Task.objects.exists())

    def test_preparation_is_separate_and_optional(self):
        from .planning import prepare_sessions

        p = new_proposal(
            self.job, self.fact.model_copy(update={"preparation": 120}), True
        )
        prepare_sessions(p)
        self.assertEqual(Proposal.objects.filter(facts__suggestion="prep").count(), 2)
        self.send(self.cmd(p))
        self.assertFalse(ScheduledBlock.objects.exists())

    def test_followup_only_once_and_closed_by_incoming(self):
        from .worker import followups, read_one

        self.box.options.update(folders=["inbox", "sent"])
        self.box.save()
        self.job.sent_at = timezone.now() - timedelta(days=4)
        self.job.folder = "sent"
        self.job.thread = "abc"
        self.job.save()
        new_proposal(self.job, self.fact.model_copy(update={"intent": "promise"}), True)
        followups(self.box)
        followups(self.box)
        q = Proposal.objects.get(facts__suggestion="followup")
        msg = sample("Bien reçu, merci")
        MockReader.messages["m2"] = msg
        other = Work.objects.create(ref="m2", box=self.box, version=1)
        with patch("courriels.worker.analyze", return_value=[]):
            read_one(MockReader(self.box), other)
        q.refresh_from_db()
        self.assertEqual(q.state, "stale")

    def test_revoked_mid_analysis_discards_result(self):
        self.job.delete()

        def revoke(*_):
            Connection.objects.filter(pk=self.box.pk).update(version=2)
            return [self.fact]

        with patch("courriels.worker.analyze", side_effect=revoke):
            tick(MockReader)
        self.assertFalse(Proposal.objects.exists())

    def test_rules_simulation_cannot_be_reused_after_another_fact(self):
        cfg = dict(
            version=1, policy=dict(sender=self.job.sender, kind="task", effect="ignore")
        )
        path = f"connections/{self.box.pk}/"
        result = self.post(path + "preview-rule", cfg).json()
        self.assertEqual(result["count"], 0)
        new_proposal(self.job, self.fact, True)
        result = self.post(path + "allow-rule", dict(**cfg, preview=result["preview"]))
        self.assertEqual(result.status_code, 409)
        self.assertFalse(Rule.objects.exists())

    def test_providers_from_signal_to_proposal_without_body_storage(self):
        import base64

        self.job.delete()
        msg = "Données à effacer après analyse. " + self.fact.quote

        def fake(method, url, token=None, params=None, **kwargs):
            if url.endswith("/profile"):
                return dict(historyId="1")
            if url.endswith("/messages"):
                return dict(messages=[dict(id="r")])
            if url.endswith("/history"):
                return dict(historyId="2", history=[])
            if url.endswith("/messages/delta"):
                return {
                    "value": [dict(id="r")],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/delta",
                }
            if url.endswith("/mailFolders/inbox"):
                return dict(id="folder")
            if "googleapis.com" in url:
                if params["format"] == "metadata":
                    return dict(
                        labelIds=["INBOX"],
                        threadId="thread",
                        internalDate=str(int(timezone.now().timestamp() * 1000)),
                        payload=dict(
                            headers=[dict(name="From", value="ecole@example.test")]
                        ),
                    )
                return dict(
                    labelIds=["INBOX"],
                    payload=dict(
                        mimeType="text/plain",
                        body=dict(data=base64.urlsafe_b64encode(msg.encode()).decode()),
                    ),
                )
            return {
                "from": {"emailAddress": dict(address="ecole@example.test")},
                "parentFolderId": "folder",
                "sentDateTime": timezone.now().isoformat(),
                "uniqueBody": dict(content=msg),
            }

        Connection.objects.create(
            user=self.other,
            provider="outlook",
            identity="o",
            address="out@example.test",
            credential=seal("refresh"),
            options=self.box.options,
            state="active",
            consent_at=timezone.now(),
        )

        def model(_, bucket, stage, schema, data):
            self.assertEqual(data["message"], msg)
            return dict(
                safety=Safety(risk="normal"),
                extract=Extraction(facts=[self.fact]),
            )[stage]

        with (
            patch("courriels.providers.api", side_effect=fake),
            patch("courriels.providers.access", return_value="stub"),
            patch("courriels.analysis.infer", side_effect=model),
            patch("courriels.worker.subscribe"),
        ):
            tick()
        self.assertEqual(Proposal.objects.count(), 2)
        self.assertFalse(Proposal.objects.filter(proof__contains="à effacer").exists())
        self.assertFalse(Task.objects.exists())

    def test_word_and_pdf_read_from_memory(self):
        from io import BytesIO

        import pymupdf
        from docx import Document

        from .analysis import document

        doc = Document()
        doc.add_paragraph(self.fact.quote)
        buf = BytesIO()
        doc.save(buf)
        self.assertIn(self.fact.quote, document("a.docx", buf.getvalue()))
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((50, 50), self.fact.quote)
            self.assertIn(self.fact.quote, document("a.pdf", pdf.tobytes()))
        with self.assertRaises(Problem):
            document("a.docx", b"malformed")

    def test_mail_origins_are_personal_and_disappear_after_undo(self):
        from types import SimpleNamespace

        from core.serializers import (
            ReminderSerializer,
            ScheduledBlockSerializer,
            TaskSerializer,
        )

        ctx = {"request": SimpleNamespace(user=self.u)}
        first = new_proposal(self.job, self.fact, False)
        event = new_proposal(
            self.job,
            self.fact.model_copy(
                update=dict(title="Cours", kind="event", start="11:00", end="12:00")
            ),
            False,
        )
        reminder = new_proposal(
            self.job,
            self.fact.model_copy(
                update=dict(title="Rappel", kind="reminder", start="16:00")
            ),
            False,
        )
        self.send(self.cmd(first, event, reminder))
        self.assertEqual(
            TaskSerializer(Task.objects.get(title="Travail"), context=ctx).data[
                "mail_origin"
            ],
            str(first.pk),
        )
        self.assertEqual(
            ScheduledBlockSerializer(ScheduledBlock.objects.get(), context=ctx).data[
                "mail_origin"
            ],
            str(event.pk),
        )
        self.assertEqual(
            ReminderSerializer(Reminder.objects.get(), context=ctx).data["mail_origin"],
            str(reminder.pk),
        )
        self.assertIsNone(
            ReminderSerializer(
                Reminder.objects.get(),
                context={"request": SimpleNamespace(user=self.other)},
            ).data["mail_origin"]
        )
        reminder.refresh_from_db()
        self.send(self.cmd(reminder, action="undo"))
        self.assertIsNone(
            ReminderSerializer(
                Reminder.objects.get(), context={"request": ctx["request"]}
            ).data["mail_origin"]
        )

    def test_v2_v3_share_read_tools_and_guard(self):
        from services.agent.tools import TOOL_MAP
        from services.agent_runtime.tools import execute_call
        from services.agent_v2.outils import _Contexte, _executer_appel
        from services.agent_v2.registre import Registre

        new_proposal(self.job, self.fact, True)
        ctx = _Contexte(self.u, Registre(), "mail-check", "Montre mes courriels")
        result = _executer_appel(ctx, TOOL_MAP["list_mail_proposals"], {})
        self.assertIn("Travail", result)
        self.assertIn(
            "mail_review_required",
            _executer_appel(ctx, TOOL_MAP["create_task"], {"title": "Interdit"}),
        )
        conv = Conversation.objects.create(user=self.u, engine_version="v3")
        run = AgentRun.objects.create(
            user=self.u, conversation=conv, payload_hash="test"
        )
        result = execute_call(run.pk, "c1", "list_mail_proposals", {})
        self.assertIn("Travail", json.dumps(result))
        self.assertEqual(
            execute_call(run.pk, "c2", "create_task", dict(title="Interdit"))["cause"],
            "mail_review_required",
        )
        self.assertFalse(Task.objects.exists())
