"""Livestream data-hardening tests.

Simulates the LiveKit webhook lifecycle (join → leave → rejoin → room_finished)
with lightweight fake event objects and asserts the durable-capture guarantees:
idempotent event log, append-only attendance intervals, reconciled left_at,
actual start/end stamps, and the rollup. Run:

    python manage.py test livestream
"""
import uuid
from unittest.mock import patch
from datetime import timedelta
from types import SimpleNamespace

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from courses.models import Batch, Board, Course, Subject
from accounts.models import LearnerProfile, Role, UserRole
from enrollments.models import Enrollment, Subscription
from livestream.consumers import CourseSessionConsumer
from livestream.models import (
    LiveSession,
    LiveSessionAttendance,
    LiveSessionAttendanceInterval,
    LiveKitWebhookEvent,
)
from livestream import views as lv

User = get_user_model()


def _evt(event, room, identity=None, eid=None):
    """Fake LiveKit webhook event with the fields our handlers read."""
    return SimpleNamespace(
        event=event,
        room=SimpleNamespace(name=room),
        participant=SimpleNamespace(identity=str(identity)) if identity else None,
        id=eid or str(uuid.uuid4()),
        created_at=0,
    )


class WebhookHardeningTests(TestCase):
    def setUp(self):
        self.teacher = User.objects.create_user(username="t@x.com", email="t@x.com", password="x")
        self.student = User.objects.create_user(username="s@x.com", email="s@x.com", password="x")
        board = Board.objects.create(name="CBSE", board_type=Board.TYPE_CENTRAL)
        self.course = Course.objects.create(board=board, title="C10", class_level=10)
        self.subject = Subject.objects.create(course=self.course, name="Physics")
        now = timezone.now()
        self.session = LiveSession.objects.create(
            course=self.course, subject=self.subject, title="Ch1",
            start_time=now - timedelta(minutes=5), end_time=now + timedelta(hours=1),
            room_name="room_test", created_by=self.teacher,
            status=LiveSession.STATUS_SCHEDULED,
        )

    def test_join_stamps_actual_start_and_opens_interval(self):
        lv._handle_participant_join(_evt("participant_joined", "room_test", self.teacher.id))
        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.actual_started_at)
        self.assertEqual(self.session.status, LiveSession.STATUS_LIVE)
        self.assertEqual(
            LiveSessionAttendanceInterval.objects.filter(
                session=self.session, user=self.teacher, left_at__isnull=True
            ).count(),
            1,
        )

    def test_rejoin_is_append_only_and_rolls_up(self):
        lv._handle_participant_join(_evt("participant_joined", "room_test", self.student.id))
        lv._handle_participant_left(_evt("participant_left", "room_test", self.student.id))
        lv._handle_participant_join(_evt("participant_joined", "room_test", self.student.id))
        lv._handle_participant_left(_evt("participant_left", "room_test", self.student.id))
        intervals = LiveSessionAttendanceInterval.objects.filter(session=self.session, user=self.student)
        self.assertEqual(intervals.count(), 2)
        self.assertTrue(all(i.left_at for i in intervals))
        rollup = LiveSessionAttendance.objects.get(session=self.session, user=self.student)
        self.assertGreaterEqual(rollup.total_seconds, 0)
        self.assertIsNotNone(rollup.left_at)

    def test_room_finished_reconciles_open_intervals(self):
        lv._handle_participant_join(_evt("participant_joined", "room_test", self.student.id))
        # student never sends participant_left — room_finished must close it
        lv._handle_room_finished(_evt("room_finished", "room_test"))
        self.assertEqual(
            LiveSessionAttendanceInterval.objects.filter(session=self.session, left_at__isnull=True).count(),
            0,
        )

    def test_room_finished_mid_class_does_not_end_the_session(self):
        """This case used to assert the opposite, and that assertion was the
        bug: this fixture's session ends an hour from now, so room_finished
        here is an EMPTY room, not a finished class. LiveKit closes an
        auto-created room after a few idle minutes, so a teacher who joined
        early to test their mic and stepped away had the class permanently
        marked COMPLETED — and was then refused entry to their own lesson,
        with no reopen path anywhere. Reconciling attendance (above) is right;
        ending the class is not."""
        lv._handle_room_finished(_evt("room_finished", "room_test"))
        self.session.refresh_from_db()
        self.assertNotEqual(self.session.status, LiveSession.STATUS_COMPLETED)

    def test_room_finished_after_the_end_does_stamp_the_session(self):
        LiveSession.objects.filter(pk=self.session.pk).update(
            end_time=timezone.now() - timedelta(hours=2))
        lv._handle_room_finished(_evt("room_finished", "room_test"))
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, LiveSession.STATUS_COMPLETED)
        self.assertIsNotNone(self.session.actual_ended_at)

    def test_webhook_event_log_is_idempotent(self):
        LiveKitWebhookEvent.objects.get_or_create(
            event_id="fixed-id",
            defaults={"event_type": "participant_joined", "room_name": "room_test",
                      "session": self.session, "processed": True},
        )
        _, created = LiveKitWebhookEvent.objects.get_or_create(
            event_id="fixed-id",
            defaults={"event_type": "participant_joined", "room_name": "room_test"},
        )
        self.assertFalse(created)
        self.assertEqual(LiveKitWebhookEvent.objects.filter(event_id="fixed-id").count(), 1)


class AdminEndpointSmokeTests(TestCase):
    """Every new admin (is_staff) endpoint answers 200 with the expected top-level
    keys for a staff user. Guards the URL wiring + response shape for Parts C & D."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username="a@x.com", email="a@x.com", password="x", is_staff=True
        )
        board = Board.objects.create(name="CBSE", board_type=Board.TYPE_CENTRAL)
        course = Course.objects.create(board=board, title="C10", class_level=10)
        subject = Subject.objects.create(course=course, name="Physics")
        now = timezone.now()
        self.session = LiveSession.objects.create(
            course=course, subject=subject, title="Ch1",
            start_time=now - timedelta(minutes=5), end_time=now + timedelta(hours=1),
            room_name="room_smoke", created_by=self.admin, status=LiveSession.STATUS_LIVE,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def _get(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, f"{url} → {r.status_code}: {r.content[:200]}")
        return r.json()

    def test_livestream_admin_endpoints(self):
        self.assertIn("data", self._get("/api/livestream/admin/streams/"))
        self.assertIn("data", self._get("/api/livestream/admin/live-now/"))
        self.assertIn("data", self._get("/api/livestream/admin/recordings/"))
        detail = self._get(f"/api/livestream/admin/streams/{self.session.id}/")
        for key in ("stream", "attendance", "chat", "viewer_samples"):
            self.assertIn(key, detail)

    def test_aggregation_endpoints(self):
        self.assertIn("data", self._get("/api/courses/admin/teacher-directory/"))
        ta = self._get("/api/activity/admin/teacher-activity/?range=7d")
        self.assertIn("kpis", ta)
        self.assertIn("feed", ta)
        mo = self._get("/api/forum/admin/moderation-overview/?range=7d")
        for key in ("kpis", "moderators", "breakdown", "queues"):
            self.assertIn(key, mo)
        an = self._get("/api/dashboard/admin/analytics/?range=30d&metric=enrollments")
        for key in ("kpis", "series", "breakdowns"):
            self.assertIn(key, an)

    def test_non_staff_is_forbidden(self):
        peon = User.objects.create_user(username="p@x.com", email="p@x.com", password="x")
        client = APIClient()
        client.force_authenticate(user=peon)
        r = client.get("/api/livestream/admin/streams/")
        self.assertIn(r.status_code, (401, 403))


@override_settings(LIVEKIT_API_KEY="test-key", LIVEKIT_API_SECRET="test-secret")
class JoinLiveSessionContextTests(TestCase):
    """join_live_session must branch on the JWT `context` claim, not on
    has_role(). Regression for: a TEACHER account has no STUDENT role (see
    signup_serializer._setup_teacher), so a teacher joining in LEARNER context
    (e.g. their own SELF learner profile) must still get a STUDENT token —
    not fall through to the has_role("TEACHER") branch and get PRESENTER."""

    def setUp(self):
        from accounts.models import LearnerProfile, Role, UserRole
        from courses.models import TeachingAssignment
        from enrollments.models import Enrollment, Subscription

        self.teacher = User.objects.create_user(
            username="t@x.com", email="t@x.com", password="x"
        )
        teacher_role, _ = Role.objects.get_or_create(name="TEACHER")
        UserRole.objects.create(
            user=self.teacher, role=teacher_role, is_active=True, is_primary=True
        )
        board = Board.objects.create(name="CBSE", board_type=Board.TYPE_CENTRAL)
        self.course = Course.objects.create(board=board, title="C10", class_level=10)
        self.subject = Subject.objects.create(course=self.course, name="Physics")
        TeachingAssignment.objects.create(subject=self.subject, teacher=self.teacher, batch=None, is_active=True)

        now = timezone.now()
        self.session = LiveSession.objects.create(
            course=self.course, subject=self.subject, title="Ch1",
            start_time=now - timedelta(minutes=5), end_time=now + timedelta(hours=1),
            room_name="room_ctx", created_by=self.teacher,
            status=LiveSession.STATUS_LIVE,
        )

        # The teacher's own SELF learner profile + an active subscription so
        # this is a clean isolate of the context-branching bug, not a
        # subscription/enrollment gap.
        self.self_profile = LearnerProfile.objects.create(
            account=self.teacher, display_name="Self", full_name="Self",
            student_id="SELF001", is_default=True,
        )
        Enrollment.objects.create(
            user=self.teacher, learner_profile=self.self_profile,
            course=self.course, status=Enrollment.STATUS_ACTIVE,
        )
        Subscription.objects.create(
            user=self.teacher, learner_profile=self.self_profile,
            course=self.course, starts_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=30),
            status=Subscription.STATUS_ACTIVE,
        )

    def _client(self, context, profile=None):
        client = APIClient()
        token = {"context": context}
        if profile is not None:
            token["active_profile"] = str(profile.id)
        client.force_authenticate(user=self.teacher, token=token)
        return client

    def test_teacher_in_learner_context_gets_student_role(self):
        client = self._client("learner", profile=self.self_profile)
        r = client.post(f"/api/livestream/sessions/{self.session.id}/join/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["role"], "STUDENT")

    def test_teacher_in_teacher_context_gets_presenter_role(self):
        client = self._client("teacher")
        r = client.post(f"/api/livestream/sessions/{self.session.id}/join/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["role"], "PRESENTER")

    def test_learner_context_without_active_profile_is_rejected(self):
        client = self._client("learner")
        r = client.post(f"/api/livestream/sessions/{self.session.id}/join/")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json().get("lock_reason"), "no_learner_profile")

    def test_status_endpoint_reachable_by_both_sides(self):
        # Student (learner-context, enrolled) — was a dead 403 fallback before
        # live_session_status existed (classroom_screen polled the
        # teacher-only detail/ endpoint).
        learner_client = self._client("learner", profile=self.self_profile)
        r = learner_client.get(f"/api/livestream/sessions/{self.session.id}/status/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], LiveSession.STATUS_LIVE)

        teacher_client = self._client("teacher")
        r = teacher_client.get(f"/api/livestream/sessions/{self.session.id}/status/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], LiveSession.STATUS_LIVE)

    def test_status_endpoint_rejects_unenrolled_learner(self):
        from accounts.models import LearnerProfile

        outsider = User.objects.create_user(
            username="o@x.com", email="o@x.com", password="x"
        )
        profile = LearnerProfile.objects.create(
            account=outsider, display_name="Out", full_name="Out",
            student_id="OUT001", is_default=True,
        )
        client = APIClient()
        client.force_authenticate(
            user=outsider,
            token={"context": "learner", "active_profile": str(profile.id)},
        )
        r = client.get(f"/api/livestream/sessions/{self.session.id}/status/")
        self.assertEqual(r.status_code, 403)

    def test_create_session_requires_teacher_context(self):
        from courses.models import Batch

        batch = Batch.objects.create(course=self.course, name="Batch A", code="A1")
        now = timezone.now()
        payload = {
            "title": "Ch2",
            "start_time": (now + timedelta(hours=1)).isoformat(),
            "end_time": (now + timedelta(hours=2)).isoformat(),
            "subject_id": str(self.subject.id),
            "batch_id": str(batch.id),
        }

        # Same teacher, but browsing in LEARNER context — must be rejected
        # before the serializer even runs (mirrors cancel/end/pause/detail).
        learner_client = self._client("learner", profile=self.self_profile)
        r = learner_client.post("/api/livestream/sessions/", payload, format="json")
        self.assertEqual(r.status_code, 403, r.content)

        teacher_client = self._client("teacher")
        r = teacher_client.post("/api/livestream/sessions/", payload, format="json")
        self.assertEqual(r.status_code, 201, r.content)


class StudentCannotEndSessionTests(TestCase):
    """A student must never be able to end a teacher's live class — only the
    session's own creator, in teacher context, can. Regression cover for the
    exact "end class" control a student's classroom UI never binds
    (ControlBar.jsx's isHost defaults false there), verified here directly
    against the API so it doesn't rely on the frontend never wiring it up."""

    def setUp(self):
        from accounts.models import LearnerProfile, Role, UserRole
        from courses.models import TeachingAssignment
        from enrollments.models import Enrollment

        self.teacher = User.objects.create_user(
            username="es_teacher@x.com", email="es_teacher@x.com", password="x"
        )
        teacher_role, _ = Role.objects.get_or_create(name="TEACHER")
        UserRole.objects.create(
            user=self.teacher, role=teacher_role, is_active=True, is_primary=True
        )
        board = Board.objects.create(name="CBSE", board_type=Board.TYPE_CENTRAL)
        self.course = Course.objects.create(board=board, title="C10", class_level=10)
        self.subject = Subject.objects.create(course=self.course, name="Physics")
        TeachingAssignment.objects.create(subject=self.subject, teacher=self.teacher, batch=None, is_active=True)

        self.student = User.objects.create_user(
            username="es_student@x.com", email="es_student@x.com", password="x"
        )
        self.profile = LearnerProfile.objects.create(
            account=self.student, display_name="S", full_name="S",
            student_id="ES001", is_default=True,
        )
        Enrollment.objects.create(
            user=self.student, learner_profile=self.profile,
            course=self.course, status=Enrollment.STATUS_ACTIVE,
        )

        now = timezone.now()
        self.session = LiveSession.objects.create(
            course=self.course, subject=self.subject, title="Live now",
            start_time=now - timedelta(minutes=5), end_time=now + timedelta(hours=1),
            room_name="room_end_guard", created_by=self.teacher,
            status=LiveSession.STATUS_LIVE,
        )

    def test_enrolled_student_cannot_end_the_class(self):
        client = APIClient()
        client.force_authenticate(
            user=self.student,
            token={"context": "learner", "active_profile": str(self.profile.id)},
        )
        r = client.post(f"/api/livestream/sessions/{self.session.id}/end/")
        self.assertEqual(r.status_code, 403, r.content)
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, LiveSession.STATUS_LIVE)  # unchanged

    def test_teacher_can_end_their_own_class(self):
        client = APIClient()
        client.force_authenticate(user=self.teacher, token={"context": "teacher"})
        r = client.post(f"/api/livestream/sessions/{self.session.id}/end/")
        self.assertEqual(r.status_code, 200, r.content)
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, LiveSession.STATUS_COMPLETED)

    def test_other_teacher_cannot_end_someone_elses_class(self):
        from accounts.models import Role, UserRole

        other_teacher = User.objects.create_user(
            username="es_other@x.com", email="es_other@x.com", password="x"
        )
        UserRole.objects.create(
            user=other_teacher, role=Role.objects.get(name="TEACHER"),
            is_active=True, is_primary=True,
        )
        client = APIClient()
        client.force_authenticate(user=other_teacher, token={"context": "teacher"})
        r = client.post(f"/api/livestream/sessions/{self.session.id}/end/")
        self.assertEqual(r.status_code, 403, r.content)

    def test_teacher_end_stamps_actual_ended_at(self):
        client = APIClient()
        client.force_authenticate(user=self.teacher, token={"context": "teacher"})
        self.assertIsNone(self.session.actual_ended_at)
        r = client.post(f"/api/livestream/sessions/{self.session.id}/end/")
        self.assertEqual(r.status_code, 200, r.content)
        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.actual_ended_at)

    def test_cannot_cancel_a_session_already_live(self):
        """Regression cover: cancel used to gate on wall-clock time against
        start_time, not session status — a teacher who joined early (no
        time gate on the teacher branch of join_live_session) could have a
        genuinely LIVE session with the cancel window still technically
        "before start_time" on the clock, letting it be cancelled out from
        under connected participants."""
        client = APIClient()
        client.force_authenticate(user=self.teacher, token={"context": "teacher"})
        r = client.post(f"/api/livestream/sessions/{self.session.id}/cancel/")
        self.assertEqual(r.status_code, 400, r.content)
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, LiveSession.STATUS_LIVE)

    def test_can_cancel_a_session_still_scheduled(self):
        scheduled = LiveSession.objects.create(
            course=self.course, subject=self.subject, title="Later",
            start_time=timezone.now() + timedelta(days=1),
            end_time=timezone.now() + timedelta(days=1, hours=1),
            room_name="room_cancel_ok", created_by=self.teacher,
            status=LiveSession.STATUS_SCHEDULED,
        )
        client = APIClient()
        client.force_authenticate(user=self.teacher, token={"context": "teacher"})
        r = client.post(f"/api/livestream/sessions/{scheduled.id}/cancel/")
        self.assertEqual(r.status_code, 200, r.content)
        scheduled.refresh_from_db()
        self.assertEqual(scheduled.status, LiveSession.STATUS_CANCELLED)


class RescheduleLiveSessionTests(TestCase):
    """PATCH sessions/<id>/reschedule/ — teacher-only edit of a still-
    SCHEDULED session's title/time. Covers the validation this reuses from
    create (ownership, status/time gating, overlap) plus the one thing
    that's different: excluding the session itself from its own overlap
    check."""

    def setUp(self):
        from accounts.models import Role, UserRole
        from courses.models import Batch, TeachingAssignment

        self.teacher = User.objects.create_user(
            username="rt@x.com", email="rt@x.com", password="x"
        )
        teacher_role, _ = Role.objects.get_or_create(name="TEACHER")
        UserRole.objects.create(
            user=self.teacher, role=teacher_role, is_active=True, is_primary=True
        )
        board = Board.objects.create(name="CBSE", board_type=Board.TYPE_CENTRAL)
        self.course = Course.objects.create(board=board, title="C10", class_level=10)
        self.subject = Subject.objects.create(course=self.course, name="Physics")
        TeachingAssignment.objects.create(subject=self.subject, teacher=self.teacher, batch=None, is_active=True)
        self.batch = Batch.objects.create(course=self.course, name="Batch A", code="A1")

        self.now = timezone.now()
        self.session = LiveSession.objects.create(
            course=self.course, subject=self.subject, batch=self.batch,
            title="Original title",
            start_time=self.now + timedelta(days=1),
            end_time=self.now + timedelta(days=1, hours=1),
            room_name="room_resched", created_by=self.teacher,
            status=LiveSession.STATUS_SCHEDULED,
        )

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.teacher, token={"context": "teacher"})
        return client

    def test_owner_can_reschedule(self):
        new_start = self.now + timedelta(days=2)
        r = self._client().patch(
            f"/api/livestream/sessions/{self.session.id}/reschedule/",
            {"title": "Moved class", "start_time": new_start.isoformat(),
             "end_time": (new_start + timedelta(hours=1)).isoformat()},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.content)
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "Moved class")
        self.assertEqual(self.session.start_time, new_start)

    def test_non_owner_rejected(self):
        other = User.objects.create_user(username="ro@x.com", email="ro@x.com", password="x")
        from accounts.models import Role, UserRole
        UserRole.objects.create(
            user=other, role=Role.objects.get(name="TEACHER"), is_active=True, is_primary=True
        )
        r = self._client(user=other).patch(
            f"/api/livestream/sessions/{self.session.id}/reschedule/",
            {"start_time": (self.now + timedelta(days=2)).isoformat()},
            format="json",
        )
        self.assertEqual(r.status_code, 403)

    def test_cannot_reschedule_to_the_past(self):
        r = self._client().patch(
            f"/api/livestream/sessions/{self.session.id}/reschedule/",
            {"start_time": (self.now - timedelta(hours=1)).isoformat(),
             "end_time": self.now.isoformat()},
            format="json",
        )
        self.assertEqual(r.status_code, 400)

    def test_cannot_edit_a_session_already_underway(self):
        self.session.status = LiveSession.STATUS_LIVE
        self.session.start_time = self.now - timedelta(minutes=5)
        self.session.save(update_fields=["status", "start_time"])
        r = self._client().patch(
            f"/api/livestream/sessions/{self.session.id}/reschedule/",
            {"title": "Nope"},
            format="json",
        )
        self.assertEqual(r.status_code, 400)

    def test_rejects_overlap_with_another_session_excluding_self(self):
        other_session = LiveSession.objects.create(
            course=self.course, subject=self.subject, batch=self.batch,
            title="Other class",
            start_time=self.now + timedelta(days=3),
            end_time=self.now + timedelta(days=3, hours=1),
            room_name="room_other", created_by=self.teacher,
            status=LiveSession.STATUS_SCHEDULED,
        )
        # Moving self.session onto other_session's slot should be rejected...
        r = self._client().patch(
            f"/api/livestream/sessions/{self.session.id}/reschedule/",
            {"start_time": other_session.start_time.isoformat(),
             "end_time": other_session.end_time.isoformat()},
            format="json",
        )
        self.assertEqual(r.status_code, 400, r.content)

        # ...but a no-op "reschedule" back onto its OWN existing slot must not
        # trip the overlap check against itself.
        r = self._client().patch(
            f"/api/livestream/sessions/{self.session.id}/reschedule/",
            {"start_time": self.session.start_time.isoformat(),
             "end_time": self.session.end_time.isoformat()},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.content)


class CourseSessionConsumerAuthTests(TransactionTestCase):
    """CourseSessionConsumer must accept a teacher assigned to the course's
    subject, not just an actively-enrolled student — regression for the
    teacher LiveSessions page's real-time updates, which the consumer
    previously rejected outright (enrollment-only check)."""

    def setUp(self):
        from courses.models import TeachingAssignment
        from enrollments.models import Enrollment

        self.teacher = User.objects.create_user(
            username="ct@x.com", email="ct@x.com", password="x"
        )
        self.student = User.objects.create_user(
            username="cs@x.com", email="cs@x.com", password="x"
        )
        self.outsider = User.objects.create_user(
            username="co@x.com", email="co@x.com", password="x"
        )
        board = Board.objects.create(name="CBSE", board_type=Board.TYPE_CENTRAL)
        self.course = Course.objects.create(board=board, title="C10", class_level=10)
        self.subject = Subject.objects.create(course=self.course, name="Physics")
        TeachingAssignment.objects.create(subject=self.subject, teacher=self.teacher, batch=None, is_active=True)
        Enrollment.objects.create(
            user=self.student, course=self.course, status=Enrollment.STATUS_ACTIVE
        )
        # An ACTIVE enrolment alone no longer admits: it lags a lapsed
        # subscription until the nightly sweep (tests_lapsed_subscription).
        now = timezone.now()
        Subscription.objects.create(
            user=self.student, course=self.course, status=Subscription.STATUS_ACTIVE,
            starts_at=now - timedelta(days=1), expires_at=now + timedelta(days=30),
        )

    def _connect(self, user):
        async def run():
            communicator = WebsocketCommunicator(
                CourseSessionConsumer.as_asgi(),
                f"/ws/course-sessions/{self.course.id}/",
            )
            # Bypassing JWTAuthMiddleware/URLRouter (out of scope here — this
            # test is about the consumer's own authorization gate).
            communicator.scope["url_route"] = {
                "kwargs": {"course_id": str(self.course.id)}
            }
            communicator.scope["user"] = user
            connected, _ = await communicator.connect()
            if connected:
                await communicator.disconnect()
            return connected

        return async_to_sync(run)()

    def test_teacher_assigned_to_course_is_accepted(self):
        self.assertTrue(self._connect(self.teacher))

    def test_enrolled_student_is_accepted(self):
        self.assertTrue(self._connect(self.student))

    def test_unrelated_user_is_rejected(self):
        self.assertFalse(self._connect(self.outsider))


class BroadcastCourseSessionsPayloadTests(TestCase):
    """broadcast_course_sessions_update must send the full
    LiveSessionListSerializer shape (computed_status/subject_name/
    course_name/description/can_join), not the old hand-rolled thin dict —
    both apps' cards render from these fields."""

    def setUp(self):
        self.teacher = User.objects.create_user(
            username="bt@x.com", email="bt@x.com", password="x"
        )
        board = Board.objects.create(name="CBSE", board_type=Board.TYPE_CENTRAL)
        self.course = Course.objects.create(board=board, title="C10", class_level=10)
        self.subject = Subject.objects.create(course=self.course, name="Physics")
        now = timezone.now()
        self.session = LiveSession.objects.create(
            course=self.course, subject=self.subject, title="Ch1",
            start_time=now + timedelta(hours=1), end_time=now + timedelta(hours=2),
            room_name="room_bcast", created_by=self.teacher,
            status=LiveSession.STATUS_SCHEDULED,
        )

    def test_broadcast_payload_has_full_serializer_shape(self):
        captured = {}

        class FakeChannelLayer:
            async def group_send(self, group, message):
                captured["group"] = group
                captured["message"] = message

        import livestream.views as views_module
        original = views_module.get_channel_layer
        views_module.get_channel_layer = lambda: FakeChannelLayer()
        try:
            views_module.broadcast_course_sessions_update(self.session)
        finally:
            views_module.get_channel_layer = original

        self.assertEqual(captured["group"], f"course_sessions_{self.course.id}")
        data = captured["message"]["data"]
        for key in (
            "id", "title", "description", "start_time", "end_time",
            "computed_status", "can_join", "subject_id", "subject_name",
            "course_name", "teacher_left_at", "status",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["computed_status"], "SCHEDULED")
        self.assertIsInstance(data, dict)


class LiveSessionBatchIsolationTest(TestCase):
    """A learner must not reach another batch's live class.

    join_live_session checked the COURSE subscription and never
    session.batch_id, so a morning-batch learner who knew a session id was
    minted a real LiveKit token for the evening batch's class. The list view
    filtered on batch; the per-id paths did not.
    """

    @classmethod
    def setUpTestData(cls):
        Role.objects.get_or_create(name="STUDENT")
        Role.objects.get_or_create(name="TEACHER")

        cls.teacher = User.objects.create_user(
            username="ls_t", email="ls_t@t.com", password="x")
        cls.course = Course.objects.create(title="Class 11")
        cls.subject = Subject.objects.create(course=cls.course, name="Maths")
        cls.morning = Batch.objects.create(course=cls.course, name="M", code="LSM")
        cls.evening = Batch.objects.create(course=cls.course, name="E", code="LSE")

        now = timezone.now()

        def learner(username, batch):
            u = User.objects.create_user(
                username=username, email=f"{username}@t.com", password="x",
                is_verified=True)
            UserRole.objects.create(
                user=u, role=Role.objects.get(name="STUDENT"),
                is_active=True, is_primary=True)
            p = LearnerProfile.objects.create(
                account=u, display_name=username, is_default=True)
            Enrollment.objects.create(
                user=u, learner_profile=p, course=cls.course, batch=batch,
                status=Enrollment.STATUS_ACTIVE)
            Subscription.objects.create(
                user=u, learner_profile=p, course=cls.course,
                status=Subscription.STATUS_ACTIVE,
                starts_at=now, expires_at=now + timedelta(days=30))
            return u, p

        cls.mine_u, cls.mine_p = learner("ls_morning", cls.morning)
        cls.other_u, cls.other_p = learner("ls_evening", cls.evening)

        cls.evening_session = LiveSession.objects.create(
            course=cls.course, subject=cls.subject, batch=cls.evening,
            title="Evening class", created_by=cls.teacher,
            room_name=f"room-{uuid.uuid4()}",
            start_time=now, end_time=now + timedelta(hours=1),
        )
        cls.shared_session = LiveSession.objects.create(
            course=cls.course, subject=cls.subject, batch=None,
            title="Everyone", created_by=cls.teacher,
            room_name=f"room-{uuid.uuid4()}",
            start_time=now, end_time=now + timedelta(hours=1),
        )

    def _client(self, user, profile):
        c = APIClient()
        c.force_authenticate(
            user=user,
            token={"context": "learner", "active_profile": str(profile.id)})
        return c

    def test_wrong_batch_is_refused_a_livekit_token(self):
        c = self._client(self.mine_u, self.mine_p)   # morning learner
        r = c.post(f"/api/livestream/sessions/{self.evening_session.id}/join/")
        self.assertEqual(r.status_code, 403, r.content)
        self.assertNotIn("token", (r.data or {}))

    # LiveKit credentials are absent in the test settings (documented in
    # CLAUDE.md), so the real token call raises. Patch it out: these tests are
    # about the GATE, not about LiveKit. Note the un-patched runs proved the
    # gate had already allowed the request — it died further down, inside
    # token minting.
    @patch("livestream.views.generate_livekit_token", return_value="fake-token")
    def test_course_wide_session_is_joinable_by_any_batch(self, _tok):
        c = self._client(self.mine_u, self.mine_p)
        r = c.post(f"/api/livestream/sessions/{self.shared_session.id}/join/")
        self.assertNotEqual(r.status_code, 403, r.content)

    @patch("livestream.views.generate_livekit_token", return_value="fake-token")
    def test_own_batch_session_is_joinable(self, _tok):
        c = self._client(self.other_u, self.other_p)   # evening learner
        r = c.post(f"/api/livestream/sessions/{self.evening_session.id}/join/")
        self.assertNotEqual(r.status_code, 403, r.content)

    def test_list_does_not_show_another_batchs_session(self):
        c = self._client(self.mine_u, self.mine_p)
        r = c.get("/api/livestream/student/sessions/")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.data["results"] if isinstance(r.data, dict) else r.data
        titles = {s["title"] for s in rows}
        self.assertIn("Everyone", titles)
        self.assertNotIn("Evening class", titles)

    def test_status_endpoint_is_batch_scoped_too(self):
        c = self._client(self.mine_u, self.mine_p)
        r = c.get(f"/api/livestream/sessions/{self.evening_session.id}/status/")
        self.assertEqual(r.status_code, 403, r.content)
