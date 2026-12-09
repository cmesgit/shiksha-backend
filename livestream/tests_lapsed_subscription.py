"""A lapsed or revoked subscription ends live-class access at once.

`Enrollment.status` only flips when the nightly expiry sweep runs. The REST
join already checked the live Subscription, but the status endpoint, every
`_require_session_participant` route, the classroom socket and the course
timetable socket gated on `Enrollment.STATUS_ACTIVE` alone — so a learner
whose subscription had expired (or been revoked) kept reading the class
until the sweep caught up.
"""
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import LearnerProfile, Role, UserRole
from courses.models import Course, Subject
from enrollments.models import Enrollment, Subscription
from livestream.consumers import CourseSessionConsumer, LiveSessionConsumer
from livestream.models import LiveSession

User = get_user_model()


class LapsedSubscriptionAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        student_role, _ = Role.objects.get_or_create(name="STUDENT")
        cls.teacher = User.objects.create_user(
            username="lap_t", email="lap_t@t.com", password="x")
        cls.course = Course.objects.create(title="Class 10")
        cls.subject = Subject.objects.create(course=cls.course, name="Physics")
        cls.user = User.objects.create_user(
            username="lap_s", email="lap_s@t.com", password="x", is_verified=True)
        UserRole.objects.create(user=cls.user, role=student_role,
                                is_active=True, is_primary=True)
        cls.profile = LearnerProfile.objects.create(
            account=cls.user, display_name="s", is_default=True)
        Enrollment.objects.create(
            user=cls.user, learner_profile=cls.profile, course=cls.course,
            status=Enrollment.STATUS_ACTIVE)
        now = timezone.now()
        cls.session = LiveSession.objects.create(
            course=cls.course, subject=cls.subject, batch=None, title="Class",
            created_by=cls.teacher, room_name=f"room-{uuid.uuid4()}",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            status=LiveSession.STATUS_LIVE,
        )

    def _subscribe(self, *, expires_in=timedelta(days=30),
                   status=Subscription.STATUS_ACTIVE):
        now = timezone.now()
        return Subscription.objects.create(
            user=self.user, learner_profile=self.profile, course=self.course,
            starts_at=now - timedelta(days=30), expires_at=now + expires_in,
            status=status,
        )

    # ── REST ──────────────────────────────────────────────────────────────

    def _status_code(self):
        c = APIClient()
        c.force_authenticate(user=self.user, token={
            "context": "learner", "active_profile": str(self.profile.id)})
        return c.get(f"/api/livestream/sessions/{self.session.id}/status/").status_code

    def test_status_allowed_with_live_subscription(self):
        self._subscribe()
        self.assertEqual(self._status_code(), 200)

    def test_status_refused_once_subscription_expired(self):
        # The sweep hasn't run: Enrollment still says ACTIVE.
        self._subscribe(expires_in=-timedelta(minutes=1))
        self.assertEqual(self._status_code(), 403)

    def test_status_refused_once_subscription_cancelled(self):
        self._subscribe(status=Subscription.STATUS_CANCELLED)
        self.assertEqual(self._status_code(), 403)

    def test_status_refused_with_no_subscription(self):
        self.assertEqual(self._status_code(), 403)

    # ── Classroom socket ──────────────────────────────────────────────────

    def _classroom_socket_allows(self):
        c = LiveSessionConsumer()
        c.user = self.user
        c.session_id = str(self.session.id)
        c.active_profile_id = str(self.profile.id)
        return c._is_authorized()

    def test_classroom_socket_follows_subscription(self):
        self.assertFalse(self._classroom_socket_allows())
        sub = self._subscribe()
        self.assertTrue(self._classroom_socket_allows())
        sub.expires_at = timezone.now() - timedelta(minutes=1)
        sub.save(update_fields=["expires_at"])
        self.assertFalse(self._classroom_socket_allows())

    # ── Course timetable socket ───────────────────────────────────────────

    def _course_socket_allows(self):
        c = CourseSessionConsumer()
        c.user = self.user
        c.course_id = str(self.course.id)
        return c._is_authorized()

    def test_course_socket_follows_subscription(self):
        self.assertFalse(self._course_socket_allows())
        sub = self._subscribe()
        self.assertTrue(self._course_socket_allows())
        sub.status = Subscription.STATUS_CANCELLED
        sub.save(update_fields=["status"])
        self.assertFalse(self._course_socket_allows())
