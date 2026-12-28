from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from core.models import AgentRun, Conversation, Task
from services.agent_runtime.engine import _read_result
from services.agent_runtime.mail_sources import Evidence
from services.agent_runtime.tools import execute_call

from . import tests as fixtures
from .analysis import Safety
from .models import Proposal
from .providers import Problem


class LookupTests(fixtures.TestCase):
    job_for = fixtures.MailTests.job_for

    def setUp(self):
        fixtures.MailTests.setUp(self)
        self.run_v3 = AgentRun.objects.create(
            user=self.u,
            conversation=Conversation.objects.create(user=self.u, engine_version="v3"),
            payload_hash="lookup",
        )
        self.i = 0

    def call(self, name="search_mail", **args):
        self.i += 1
        return execute_call(self.run_v3.pk, f"c{self.i}", name, args)

    def proposal(self, day, hour="", state="pending"):
        fact = self.fact.model_dump()
        fact.update(date=day, start=hour, title="Überprüfung")
        return Proposal.objects.create(
            job=self.job,
            box=self.box,
            facts=fact,
            original=fact,
            signature=str(Proposal.objects.count()),
            state=state,
        )

    def test_dates_filtered_before_pagination(self):
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        for _ in range(11):
            self.proposal(self.day)
        for state in ("ignored", "undone", "stale", "duplicate"):
            self.proposal(self.day, state=state)
        for _ in range(10):
            self.proposal(yesterday)
        self.proposal("")
        first = self.call(period="upcoming")["data"]
        second = self.call(period="upcoming", offset=first["next_offset"])["data"]
        rows = first["results"] + second["results"]
        self.assertEqual(len({p["id"] for p in rows}), 11)
        self.assertTrue(
            all(p["date"] == self.day and p["state"] == "pending" for p in rows)
        )
        self.assertFalse(second["more"])
        self.assertEqual(self.call(kind="event")["data"]["results"], [])
        self.assertEqual(
            self.call(from_date=self.day, to_date=self.day)["data"]["results"][0][
                "date"
            ],
            self.day,
        )
        self.assertEqual(
            self.call(from_date=self.day, to_date=yesterday)["cause"],
            "invalid_arguments",
        )

    def test_time_today_and_undated(self):
        now = timezone.localtime().replace(hour=12, minute=25)
        day = now.date().isoformat()
        for hour in ("", "08:45", "12:25", "21:00"):
            self.proposal(day, hour)
        self.proposal("")
        with patch("services.agent.tools.mail.timezone.localtime", return_value=now):
            self.assertEqual(
                [r["start"] for r in self.call(period="upcoming")["data"]["results"]],
                ["", "12:25", "21:00"],
            )
            self.assertEqual(
                [r["start"] for r in self.call(period="past")["data"]["results"]],
                ["08:45"],
            )

    def test_disconnected_is_not_setup(self):
        self.box.delete()
        r = self.call("list_mail_connections", provider="gmail", verify=True)
        self.assertEqual(r["data"]["count"], 0)
        self.assertEqual(r["data"]["status"], "disconnected")
        self.assertNotIn("setup", r["message"])

    def test_failed_jobs_are_not_an_empty_success(self):
        self.job.state = "failed"
        self.job.save()
        data = self.call(period="upcoming")["data"]
        self.assertTrue(data["partial"])
        self.assertEqual(data["messages_incomplete"], 1)
        self.assertEqual(data["results"], [])

    @patch("openai.OpenAI")
    def test_lookup_prompt_and_extraction_use_server_owned_passages(self, client):
        import json

        from django.test import override_settings

        from .analysis import Extraction, infer

        create = client.return_value.chat.completions.create
        message = create.return_value.choices[0].message
        create.return_value.usage.total_tokens = 55
        with override_settings(OPENAI_API_KEY="fixture"):
            message.content = '{"indices":[2]}'
            infer(self.box, "chat", "lookup", Evidence, {"message": {2: "texte"}})
            self.assertIn(
                "Recherche documentaire",
                create.call_args.kwargs["messages"][0]["content"],
            )
            message.content = json.dumps(
                {
                    "facts": [
                        {
                            "kind": "event",
                            "intent": "confirmed",
                            "date": self.day,
                            "title": "Atelier",
                            "basis": "appointment",
                            "passage": 2,
                        },
                        {
                            "kind": "reminder",
                            "intent": "confirmed",
                            "title": "Annonce",
                            "basis": "information",
                            "passage": 1,
                        },
                    ]
                }
            )
            text = "Atelier\nDate du rendez-vous " + self.day
            result = infer(self.box, "import", "extract", Extraction, {"message": text})
            self.assertEqual(len(result.facts), 1)
            self.assertEqual(result.facts[0].quote, text.splitlines()[1])
            with self.assertRaises(Problem):
                infer(
                    self.box,
                    "import",
                    "extract",
                    Extraction,
                    {"message": "Une seule ligne"},
                )

    def test_past_date_without_time_is_not_a_pending_reminder(self):
        fact = self.fact.model_copy(update={"kind": "reminder", "date": "2021-01-31"})
        item = fixtures.new_proposal(self.job, fact, True)
        self.assertEqual(item.state, "past")
        self.assertEqual(self.call("list_mail_proposals")["data"]["results"], [])

    @patch("courriels.analysis.infer")
    def test_review_can_keep_two_distinct_items_on_same_day(self, infer):
        from .analysis import Extraction, Review, analyze

        facts = [
            self.fact.model_copy(update={"title": t})
            for t in ("Dossier", "Copie", "Examen")
        ]
        review = Review(
            supported=[{"candidate": 1, "passage": 1}, {"candidate": 3, "passage": 2}]
        )
        infer.side_effect = [Safety(risk="normal"), Extraction(facts=facts), review]
        result = analyze(
            self.box,
            self.job,
            fixtures.sample(self.fact.quote + "\nExamen le " + self.day),
        )
        self.assertEqual([f.title for f in result], ["Dossier", "Examen"])
        self.assertEqual(result[1].quote, "Examen le " + self.day)

    @patch("courriels.analysis.infer")
    def test_review_cannot_invent_a_candidate(self, infer):
        from .analysis import Extraction, Review, analyze

        infer.side_effect = [
            Safety(risk="normal"),
            Extraction(facts=[self.fact, self.fact]),
            Review(supported=[{"candidate": 5, "passage": 1}]),
        ]
        with self.assertRaises(Problem):
            analyze(self.box, self.job, fixtures.sample(self.fact.quote))

    def lookup(self):
        return self.call(
            "search_mail_sources",
            terms=["Atelier"],
            question="Quelle date pour le changement ?",
        )

    @patch("services.agent_runtime.mail_sources.infer")
    @patch("courriels.providers.Reader")
    def test_message_without_proposal_is_read_only_and_bounded(self, reader, infer):
        quote = "Fermeture le 3 mai."
        api = reader.return_value
        api.box = self.box
        api.get.return_value = {"messages": [{"id": "m1"}, {"id": "unrelated"}]}
        api.message.return_value = fixtures.sample(
            "Atelier\n" + quote + "\nInformation privée."
        )
        infer.side_effect = [Safety(risk="normal"), Evidence(indices=[2])]
        r = self.lookup()
        self.assertTrue(r["success"], r)
        self.assertEqual(r["data"]["results"][0]["quotes"], [quote])
        self.assertNotIn("Information privée", str(r))
        self.assertFalse(Proposal.objects.exists())
        api.message.assert_called_once_with("m1")
        self.assertFalse(reader.call_args.args[0].options["documents"])
        self.assertNotIn(quote, str(self.run_v3.events.first().data))
        self.assertEqual(
            self.call("create_task", title="test")["cause"], "mail_review_required"
        )
        self.assertFalse(Task.objects.exists())
        self.box.delete()
        self.assertEqual(
            _read_result(self.run_v3.pk, r["operation_id"], [], 0, 8)["cause"],
            "box_unavailable",
        )
        self.i = 0
        self.assertEqual(self.lookup()["cause"], "box_unavailable")

    @patch("services.agent_runtime.mail_sources.infer")
    @patch("courriels.providers.Reader")
    def test_injection_unverified_quote_and_missing_access(self, reader, infer):
        api = reader.return_value
        api.box = self.box
        api.get.return_value = {"messages": [{"id": "m1"}]}
        api.message.return_value = fixtures.sample("Une autre date.")
        infer.side_effect = [
            Safety(risk="agent_manipulation"),
            Safety(risk="normal"),
            Evidence(indices=[999]),
        ]
        for _ in range(2):
            r = self.lookup()
            self.assertFalse(r["success"])
            self.assertNotIn("Date inventée", str(r))
        api.message.side_effect = Problem("Accès expiré", 401)
        self.assertFalse(self.lookup()["success"])
        self.box.refresh_from_db()
        self.assertEqual(self.box.state, "expired")

    @patch("courriels.providers.Reader")
    def test_scope_and_search_syntax(self, reader):
        self.job.version = 10
        self.job.save()
        api = reader.return_value
        api.box = self.box
        api.get.return_value = {"messages": [{"id": "m1"}]}
        self.assertEqual(self.lookup()["data"]["inspected"], 0)
        api.message.assert_not_called()
        self.assertEqual(
            self.call("search_mail_sources", terms=["in:trash"], question="quoi")[
                "cause"
            ],
            "invalid_arguments",
        )
        self.assertFalse(
            self.call(
                "search_mail_sources",
                terms=["test"],
                question="quoi",
                box="ca35d25c-c4fa-4f4b-81c5-ab6b87594369",
            )["success"]
        )
        self.assertEqual(reader.call_count, 1)

    def test_clean_redirect_on_success_failure_and_reload(self):
        for ok in [True, False]:
            with patch(
                "courriels.views.finish", side_effect=None if ok else Problem("Refus")
            ) as finish:
                r = self.api.get(
                    "/api/mail/oauth/gmail/", {"code": "unused", "state": "unused"}
                )
                self.assertEqual(r.status_code, 303)
                self.assertNotIn("?", r["Location"])
                self.assertEqual(r["Referrer-Policy"], "no-referrer")
                from urllib.parse import urljoin

                for _ in range(2):
                    page = self.api.get(
                        urljoin("/api/mail/oauth/gmail/", r["Location"])
                    )
                    self.assertContains(
                        page, "Compte relié" if ok else "Connexion interrompue"
                    )
                finish.assert_called_once()
