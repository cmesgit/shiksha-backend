"""In-app counselling room (decision D1): who may join, when, and what is
recorded. The token itself is decoded, because a 200 carrying a token for
the wrong room is exactly the failure a status-code test would miss."""

from datetime import timedelta

import jwt
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import LearnerProfile
from counseling.models import Appointment, CounselorProfile

User = get_user_model()
LK = dict(LIVEKIT_API_KEY="testkey", LIVEKIT_API_SECRET="testsecret-" + "x" * 32,
          LIVEKIT_URL="wss://lk.example.test")


def student_join(a): return f"/api/counseling/appointments/{a}/join/"
def counselor_join(a): return f"/api/counseling/counselor/appointments/{a}/join/"


@override_settings(**LK)
class RoomTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.parent = User.objects.create_user(
            email="rm-parent@example.com", username="rmparent", password="x" * 14)
        cls.child_a = LearnerProfile.objects.create(
            account=cls.parent, display_name="Child A",
            relationship=LearnerProfile.RELATIONSHIP_DEPENDENT)
        cls.child_b = LearnerProfile.objects.create(
            account=cls.parent, display_name="Child B",
            relationship=LearnerProfile.RELATIONSHIP_DEPENDENT)
        cls.cuser = User.objects.create_user(
            email="rm-c@example.com", username="rmc", password="x" * 14)
        cls.counselor = CounselorProfile.objects.create(
            user=cls.cuser, display_name="Asha Verma",
            status=CounselorProfile.STATUS_APPROVED, is_listed=True)
        cls.other_cuser = User.objects.create_user(
            email="rm-c2@example.com", username="rmc2", password="x" * 14)
        CounselorProfile.objects.create(
            user=cls.other_cuser, display_name="Someone Else",
            status=CounselorProfile.STATUS_APPROVED, is_listed=True)

    def appt(self, starts_in=timedelta(minutes=5), status=Appointment.STATUS_CONFIRMED):
        return Appointment.objects.create(
            learner_profile=self.child_a, booked_by=self.parent,
            counselor=self.counselor, scheduled_at=timezone.now() + starts_in,
            duration_minutes=45, status=status)

    def as_child(self, profile=None):
        self.client.force_authenticate(
            self.parent, token={"context": "learner",
                                "active_profile": str((profile or self.child_a).id)})

    def claims(self, res):
        return jwt.decode(res.data["token"], options={"verify_signature": False})

    # ── when ─────────────────────────────────────────────────────────

    def test_both_sides_get_a_token_for_the_same_room_inside_the_window(self):
        a = self.appt()
        self.as_child()
        s = self.client.post(student_join(a.id))
        self.client.force_authenticate(self.cuser)
        c = self.client.post(counselor_join(a.id))
        self.assertEqual((s.status_code, c.status_code), (200, 200), (s.data, c.data))
        self.assertEqual(s.data["room"], c.data["room"])
        self.assertEqual(self.claims(s)["video"]["room"], f"counseling-appt-{a.id}")
        self.assertNotEqual(s.data["identity"], c.data["identity"])
        self.assertEqual(s.data["ws_url"], "wss://lk.example.test")

    def test_room_is_closed_before_the_lead_window(self):
        a = self.appt(starts_in=timedelta(minutes=30))
        self.as_child()
        res = self.client.post(student_join(a.id))
        self.assertEqual(res.status_code, 403)
        self.assertIn("10 minutes", res.data["detail"])

    def test_room_is_closed_after_the_grace_window(self):
        a = self.appt(starts_in=-timedelta(minutes=45 + 31))
        self.as_child()
        self.assertEqual(self.client.post(student_join(a.id)).status_code, 403)

    def test_a_request_is_not_joinable(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        self.as_child()
        res = self.client.post(student_join(a.id))
        self.assertEqual(res.status_code, 403)
        self.assertNotIn("token", res.data)

    # ── who ──────────────────────────────────────────────────────────

    def test_a_sibling_cannot_enter_another_childs_session(self):
        a = self.appt()
        self.as_child(self.child_b)
        self.assertEqual(self.client.post(student_join(a.id)).status_code, 404)

    def test_another_counsellor_cannot_enter(self):
        a = self.appt()
        self.client.force_authenticate(self.other_cuser)
        self.assertEqual(self.client.post(counselor_join(a.id)).status_code, 404)

    def test_the_student_endpoint_does_not_admit_the_counsellor_as_a_student(self):
        a = self.appt()
        self.client.force_authenticate(self.cuser)
        self.assertEqual(self.client.post(student_join(a.id)).status_code, 404)

    # ── what is recorded ─────────────────────────────────────────────

    def test_first_entry_is_stamped_once_per_side(self):
        a = self.appt()
        self.as_child()
        self.client.post(student_join(a.id))
        a.refresh_from_db()
        first = a.student_joined_at
        self.assertIsNotNone(first)
        self.assertIsNone(a.counselor_joined_at)
        self.client.post(student_join(a.id))
        a.refresh_from_db()
        self.assertEqual(a.student_joined_at, first)

    def test_appointment_payload_carries_the_window(self):
        a = self.appt()
        self.as_child()
        row = self.client.get("/api/counseling/appointments/").data["results"][0]
        self.assertEqual(row["id"], a.id)
        for key in ("join_opens_at", "join_closes_at", "student_joined_at", "counselor_joined_at"):
            self.assertIn(key, row)
