from datetime import timedelta, time
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase
from .models import UserPlace, Task, ScheduledBlock
from services.scheduling.journeys import for_date
from services.agent.tools import (
    schedule_task_at,
    find_free_slots,
    create_block,
    search_places,
    estimate_trip,
    replace_schedule,
)
from services.scheduling.constraints import fixed_constraints
from services import routing


class JourneyTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("trips")
        self.client.force_authenticate(self.user)
        self.day = timezone.localdate() + timedelta(days=2)
        self.a, self.b, self.c = [
            UserPlace.objects.create(
                user=self.user,
                name=name,
                latitude=48,
                longitude=-71 - i,
                confirmed=True,
                kind="home" if not i else "other",
            )
            for i, name in enumerate(("Maison", "Campus", "Gym"))
        ]
        self.p = self.user.profile
        self.p.transport_time_minutes = 20
        self.p.prep_time_minutes = 0
        self.p.safety_margin_minutes = 5
        self.p.save()
        fake = patch("services.routing._road", return_value=(721, 7900, "Test"))
        self.patcher = fake
        self.mock = fake.start()
        self.addCleanup(fake.stop)
        from django.core.cache import cache

        cache.clear()

    def book(self, p, start, end):
        return schedule_task_at.execute(
            self.user,
            title=p.name if p else "Visio",
            date=str(self.day),
            start_time=start,
            end_time=end,
            place_id=p.pk if p else None,
        )

    def test_spillovers_and_overnight(self):
        self.p.start_from_home = self.p.return_home = True
        self.p.save()
        self.assertTrue(self.book(self.b, "00:10", "23:55").success)
        before = fixed_constraints(self.user, self.day - timedelta(days=1))
        after = fixed_constraints(self.user, self.day + timedelta(days=1))
        self.assertIn((1432, 1440), [(r.start, r.end) for r in before])
        self.assertIn((0, 8), [(r.start, r.end) for r in after])
        self.day += timedelta(days=1)
        self.assertFalse(self.book(None, "00:01", "00:07").success)
        self.assertTrue(self.book(self.b, "21:00", "03:00").success)
        tomorrow = for_date(self.user, self.day + timedelta(days=1))[1]
        self.assertEqual([f["departure"] for f in tomorrow], ["03:00"])

    @patch("services.routing.enabled", return_value=True)
    @patch("services.routing.candidates", return_value=[dict(label="Campus", id="abc")])
    @patch("services.routing.selected")
    def test_no_cross_account_choice(self, selected, *_):
        response = self.client.post(
            "/api/places/search/", dict(query="campus"), format="json"
        )
        self.client.force_authenticate(get_user_model().objects.create_user("nouveau"))
        result = self.client.post(
            "/api/places/confirm/",
            dict(name="X", choice=response.data[0]["choice"]),
            format="json",
        )
        self.assertEqual(result.status_code, 400)
        selected.assert_not_called()

    def test_reconnect_after_removal(self):
        self.book(self.a, "08:00", "09:00")
        self.book(self.b, "10:00", "11:00")
        self.book(self.c, "12:00", "13:00")
        ScheduledBlock.objects.filter(user=self.user, task__place=self.b).delete()
        self.assertEqual(
            [
                (r["origin"], r["destination"])
                for r in for_date(self.user, self.day)[1]
                if r["status"] == "estimated"
            ],
            [("Maison", "Gym")],
        )

    def test_direct(self):
        self.assertTrue(self.book(self.a, "09:00", "10:00").success)
        self.assertTrue(self.book(None, "10:00", "10:30").success)
        self.assertTrue(self.book(self.b, "11:00", "12:00").success)
        self.assertTrue(self.book(self.b, "12:00", "12:15").success)
        self.assertTrue(self.book(self.c, "13:00", "14:00").success)
        trips = [
            c for c in fixed_constraints(self.user, self.day) if c.kind == "transport"
        ]
        self.assertEqual(
            [(c.source["journey"]["origin"], c.start, c.end) for c in trips],
            [("Maison", 642, 655), ("Campus", 762, 775)],
        )
        self.assertEqual(
            self.client.post(
                "/api/places/journeys/", {"date": str(self.day)}, format="json"
            ).status_code,
            200,
        )

    def test_conflict_and_shift(self):
        self.book(self.a, "09:00", "10:00")
        self.book(self.c, "12:00", "13:00")
        fail = self.book(self.b, "10:10", "11:00")
        self.assertEqual(fail.cause, "planning_conflict")
        self.assertIn("Maison → Campus", fail.message)
        self.assertEqual(Task.objects.count(), 2)
        self.assertFalse(self.book(self.b, "10:30", "11:50").success)
        result = find_free_slots.execute(
            self.user, date=str(self.day), min_duration_minutes=60, place_id=self.b.pk
        )
        self.assertTrue(
            any("10:18" in str(g) for g in result.data["free_slots"]),
            result.data["free_slots"],
        )
        option = next(g for g in result.data["free_slots"] if g["start_time"] == "10:18")
        self.assertFalse(option["travel_unverified"])
        self.assertEqual([f["origin"] for f in option["journeys"]], ["Maison", "Campus"])
        from services.agent_v2.outils import _creneaux
        buttons = _creneaux(self.user, self.day, 60, 610, place_id=self.b.pk)
        self.assertIn((618, 678), buttons)
        self.assertNotIn((600, 660), buttons)
        self.assertTrue(self.book(self.b, "10:18", "11:18").success)
        self.assertEqual(
            [
                c.source["journey"]["origin"]
                for c in fixed_constraints(self.user, self.day)
                if c.kind == "transport"
            ],
            ["Maison", "Campus"],
        )

    def test_unavailable_and_no_phantom(self):
        self.mock.return_value = None
        self.book(self.a, "09:00", "10:00")
        self.book(self.c, "12:00", "13:00")
        spans, facts = for_date(self.user, self.day)
        self.assertFalse(spans)
        self.assertEqual(facts[-1]["reason"], "route_unavailable")
        self.assertFalse(
            estimate_trip.execute(
                self.user,
                date=str(self.day),
                origin_id=self.a.pk,
                destination_id=self.c.pk,
                arrival="13:00",
            ).success
        )

    def test_opt_in_return(self):
        self.p.start_from_home = self.p.return_home = True
        self.p.save()
        self.book(self.b, "09:00", "10:00")
        self.assertEqual(
            [r["departure"] for r in for_date(self.user, self.day)[1]],
            ["08:42", "10:00"],
        )
        self.assertEqual(
            self.mock.call_args_list[0].args[0], self.mock.call_args_list[1].args[1]
        )

    def test_ownership_and_no_coordinates_in_agent(self):
        other = get_user_model().objects.create_user("not-me")
        secret = UserPlace.objects.create(user=other, name="Privé", confirmed=True)
        self.assertFalse(self.book(secret, "09:00", "10:00").success)
        data = search_places.execute(self.user).data
        self.assertEqual(data["count"], 3)
        self.assertNotIn("longitude", str(data))
        self.assertEqual(
            self.client.post(
                "/api/places/confirm/",
                dict(name="X", latitude=100, longitude=4),
                format="json",
            ).status_code,
            400,
        )
        result = self.client.post(
            "/api/places/confirm/",
            dict(name="Bibliothèque", latitude=48, longitude=-70),
            format="json",
        )
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.data["confirmed"])

    def test_recurrence(self):
        self.book(self.a, "09:00", "10:00")
        r = create_block.execute(
            self.user,
            title="Cours",
            block_type="course",
            days=[self.day.weekday()],
            start_time="10:05",
            end_time="11:00",
            place_id=self.b.pk,
            flexibility="fixed",
        )
        self.assertEqual(r.cause, "planning_conflict", r.message)

    def test_route_approval_and_edit(self):
        self.book(self.a, "08:00", "09:00")
        self.book(self.c, "10:00", "11:00")
        p = {
            "placements": [
                dict(
                    title="Réunion",
                    place_id=self.b.pk,
                    date=str(self.day),
                    start_time="10:00",
                    end_time="11:00",
                )
            ],
            "on_conflict": "release",
        }
        plan = replace_schedule.prepare(self.user, p)
        card = replace_schedule.card(self.user, p, plan)
        self.assertEqual(card["journeys"][-1]["destination"], "Campus")
        self.assertTrue(card["suggestions"], card)
        row = card["suggestions"][0]
        self.assertEqual(row["start"], "11:18")
        self.assertEqual(row["journeys"][-1]["origin"], "Campus")
        result = replace_schedule.execute(
            self.user, **p, _approved_fingerprint=plan["fingerprint"], _shifts=["11:18"]
        )
        self.assertTrue(result.success, result.message)
        self.assertEqual(len(for_date(self.user, self.day)[0]), 4)

    @patch("services.journey_alerts.send_visible", return_value=1)
    @patch("services.journey_alerts.has_device", return_value=True)
    def test_departures_use_actual_origin_and_dedupe(self, device, send):
        from services.scheduling.journeys import at
        from services.journey_alerts import notify_due

        self.book(self.a, "09:00", "10:00")
        self.book(self.b, "11:00", "12:00")
        for minute in [640, 642, 642, 643]:
            notify_due(at(self.day, minute))
        self.assertEqual(send.call_count, 1)
        self.assertIn("Maison → Campus", send.call_args.args[2])

    def test_aws_request_and_cache(self):
        import boto3, os
        from botocore.stub import Stubber, ANY
        from services.scheduling.journeys import at

        self.patcher.stop()
        client = boto3.client(
            "geo-routes",
            region_name="ca-central-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        with (
            patch.dict(os.environ, PLANNER_ROUTING="aws"),
            patch("services.routing.aws", return_value=client),
            Stubber(client) as stub,
        ):
            stub.add_response(
                "calculate_routes",
                {
                    "LegGeometryFormat": "FlexiblePolyline",
                    "Notices": [],
                    "PricingBucket": "Core",
                    "Routes": [
                        {
                            "Legs": [],
                            "MajorRoadLabels": [],
                            "Summary": {"Duration": 601, "Distance": 2345},
                        }
                    ],
                },
                {
                    "Origin": [-71, 48],
                    "Destination": [-72, 48],
                    "TravelMode": "Car",
                    "LegAdditionalFeatures": ["Summary"],
                    "ArrivalTime": ANY,
                    "Traffic": {"Usage": "UseTrafficData"},
                },
            )
            for _ in range(2):
                self.assertEqual(
                    routing.estimate(self.a, self.b, at(self.day, 720))["minutes"], 11
                )
            stub.assert_no_pending_responses()

    @patch("services.routing.requests.post")
    def test_transit_walk_and_wait(self, post):
        import os
        from services.scheduling.journeys import at

        instant = at(self.day, 720)
        post.return_value.json.return_value = {
            "routes": [
                {
                    "distanceMeters": 6500,
                    "legs": [
                        {
                            "steps": [
                                {"staticDuration": "150s"},
                                {
                                    "transitDetails": {
                                        "stopDetails": {
                                            "departureTime": (
                                                instant - timedelta(minutes=15)
                                            ).isoformat()
                                        }
                                    }
                                },
                            ]
                        }
                    ],
                }
            ]
        }
        with patch.dict(os.environ, GOOGLE_ROUTES_API_KEY="test"):
            self.assertEqual(
                routing.estimate(self.a, self.b, instant, mode="transit")["minutes"], 18
            )
            self.assertNotIn("key=", post.call_args.args[0])
            self.assertEqual(post.call_args.kwargs["headers"]["X-Goog-Api-Key"], "test")

    def test_gps_temporary(self):
        self.day = timezone.localdate()
        self.book(self.b, "23:58", "23:59")
        with patch(
            "services.scheduling.journeys.timezone.now",
            return_value=timezone.make_aware(
                __import__("datetime").datetime.combine(self.day, time(9))
            ),
        ):
            response = self.client.post(
                "/api/places/journeys/",
                dict(date=str(self.day), latitude=48, longitude=-74),
                format="json",
            )
        self.assertEqual(response.data["journeys"][0]["origin"], "Ma position")
        self.assertEqual(UserPlace.objects.count(), 3)
        self.assertFalse(UserPlace.objects.filter(longitude=-74).exists())
