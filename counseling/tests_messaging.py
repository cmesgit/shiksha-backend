"""Case-scoped counsellor <-> learner messaging (decision D2)."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import LearnerProfile
from counseling import messaging
from counseling.models import Appointment, CaseMessage, CounselorProfile
from notifications.models import Notification

User = get_user_model()


def s_url(a): return f"/api/counseling/appointments/{a}/messages/"
def c_url(a): return f"/api/counseling/counselor/appointments/{a}/messages/"


@override_settings(COUNSELLING_MESSAGING_ENABLED=True)
class MessagingTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.parent = User.objects.create_user(
            email="mg-parent@example.com", username="mgparent", password="x" * 14)
        cls.child_a = LearnerProfile.objects.create(
            account=cls.parent, display_name="Child A",
            relationship=LearnerProfile.RELATIONSHIP_DEPENDENT)
        cls.child_b = LearnerProfile.objects.create(
            account=cls.parent, display_name="Child B",
            relationship=LearnerProfile.RELATIONSHIP_DEPENDENT)
        cls.cuser = User.objects.create_user(
            email="mg-c@example.com", username="mgc", password="x" * 14)
        cls.counselor = CounselorProfile.objects.create(
            user=cls.cuser, display_name="Asha Verma",
            status=CounselorProfile.STATUS_APPROVED, is_listed=True)
        cls.other_cuser = User.objects.create_user(
            email="mg-c2@example.com", username="mgc2", password="x" * 14)
        CounselorProfile.objects.create(
            user=cls.other_cuser, display_name="Other",
            status=CounselorProfile.STATUS_APPROVED, is_listed=True)

    def appt(self, status=Appointment.STATUS_CONFIRMED, days=2, learner=None):
        return Appointment.objects.create(
            learner_profile=learner or self.child_a, booked_by=self.parent,
            counselor=self.counselor, status=status,
            scheduled_at=timezone.now() + timedelta(days=days))

    def as_child(self, lp=None):
        self.client.force_authenticate(self.parent, token={
            "context": "learner", "active_profile": str((lp or self.child_a).id)})

    def test_round_trip_and_read_marking(self):
        a = self.appt()
        self.as_child()
        res = self.client.post(s_url(a.id), {"body": "Can we talk about PCB vs PCM?"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data["mine"])
        n = Notification.objects.get(recipient=self.cuser, verb="counseling.message")
        self.assertIn("PCB vs PCM", n.body)

        self.client.force_authenticate(self.cuser)
        got = self.client.get(c_url(a.id)).data
        self.assertEqual(len(got["results"]), 1)
        self.assertFalse(got["results"][0]["mine"])
        self.assertIsNone(got["closed_reason"])
        self.assertIsNotNone(CaseMessage.objects.get().read_at)

        self.client.post(c_url(a.id), {"body": "Yes — bring your marks."}, format="json")
        self.assertTrue(Notification.objects.filter(
            recipient=self.parent, verb="counseling.message").exists())

    def test_thread_spans_appointments_with_the_same_counsellor(self):
        old = self.appt(status=Appointment.STATUS_COMPLETED, days=-3)
        new = self.appt()
        self.as_child()
        self.client.post(s_url(old.id), {"body": "Thanks for last time"}, format="json")
        self.assertEqual(len(self.client.get(s_url(new.id)).data["results"]), 1)

    def test_closed_after_aftercare_but_history_stays_readable(self):
        a = self.appt(status=Appointment.STATUS_COMPLETED, days=-3)
        CaseMessage.objects.create(counselor=self.counselor, learner_profile=self.child_a,
                                   sender=self.cuser, from_counselor=True, body="Report is up")
        Appointment.objects.filter(pk=a.pk).update(
            scheduled_at=timezone.now() - messaging.AFTERCARE - timedelta(days=1))
        self.as_child()
        got = self.client.get(s_url(a.id)).data
        self.assertEqual(len(got["results"]), 1)
        self.assertTrue(got["closed_reason"])
        self.assertEqual(self.client.post(s_url(a.id), {"body": "hi"}, format="json").status_code, 403)

    def test_declined_or_cancelled_only_is_closed(self):
        a = self.appt(status=Appointment.STATUS_REJECTED)
        self.as_child()
        self.assertEqual(self.client.post(s_url(a.id), {"body": "hi"}, format="json").status_code, 403)

    def test_a_sibling_cannot_read_the_thread(self):
        a = self.appt()
        self.as_child(self.child_b)
        self.assertEqual(self.client.get(s_url(a.id)).status_code, 404)

    def test_another_counsellor_cannot_read_the_thread(self):
        a = self.appt()
        self.client.force_authenticate(self.other_cuser)
        self.assertEqual(self.client.get(c_url(a.id)).status_code, 404)

    def test_empty_and_overlong_messages_are_refused(self):
        a = self.appt()
        self.as_child()
        self.assertEqual(self.client.post(s_url(a.id), {"body": "  "}, format="json").status_code, 400)
        self.assertEqual(self.client.post(s_url(a.id), {"body": "x" * 2001},
                                          format="json").status_code, 400)

    def test_rate_limit(self):
        a = self.appt()
        self.as_child()
        for i in range(messaging.RATE_MAX):
            self.assertEqual(self.client.post(s_url(a.id), {"body": f"m{i}"},
                                              format="json").status_code, 201)
        self.assertEqual(self.client.post(s_url(a.id), {"body": "one more"},
                                          format="json").status_code, 429)


class MessagingOffTests(APITestCase):
    def test_off_by_default_and_flag_reaches_the_payload(self):
        self.assertFalse(messaging.enabled())
        u = User.objects.create_user(email="mo@example.com", username="mo", password="x" * 14)
        lp = LearnerProfile.objects.create(account=u, display_name="L", is_default=True)
        cu = User.objects.create_user(email="mo-c@example.com", username="moc", password="x" * 14)
        c = CounselorProfile.objects.create(user=cu, display_name="C",
                                            status=CounselorProfile.STATUS_APPROVED)
        a = Appointment.objects.create(learner_profile=lp, booked_by=u, counselor=c,
                                       scheduled_at=timezone.now() + timedelta(days=1))
        self.client.force_authenticate(u)
        self.assertEqual(self.client.get(s_url(a.id)).status_code, 404)
        self.assertFalse(self.client.get("/api/counseling/appointments/").data["results"][0]["messaging_enabled"])
