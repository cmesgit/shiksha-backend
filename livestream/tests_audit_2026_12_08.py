"""Regressions from the 2026-12-08 site audit (AUDIT_2026-12-08.md).

Live classes are STRICTLY batch-scoped: an un-batched learner sees only
course-wide classes (StudentLiveSessionListView, _learner_may_access_session).
Every notification about a class must reach exactly the people who can see it.
"""
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import LearnerProfile, Role, UserRole
from activity.models import Activity
from courses.models import Batch, Course, Subject, TeachingAssignment
from enrollments.models import Enrollment
from livestream.consumers import CourseSessionConsumer
from livestream.models import LiveSession
from notifications.models import Notification

User = get_user_model()


class LiveSessionAudienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Role.objects.get_or_create(name="STUDENT")
        teacher_role, _ = Role.objects.get_or_create(name="TEACHER")
        cls.teacher = User.objects.create_user(
            username="aud_t", email="aud_t@t.com", password="x")
        UserRole.objects.create(user=cls.teacher, role=teacher_role,
                                is_active=True, is_primary=True)
        cls.course = Course.objects.create(title="Class 9")
        cls.subject = Subject.objects.create(course=cls.course, name="Maths")
        TeachingAssignment.objects.create(subject=cls.subject, teacher=cls.teacher,
                                          batch=None, is_active=True)
        cls.morning = Batch.objects.create(course=cls.course, name="M", code="AUM")
        cls.evening = Batch.objects.create(course=cls.course, name="E", code="AUE")

        def learner(name, batch):
            u = User.objects.create_user(username=name, email=f"{name}@t.com",
                                         password="x", is_verified=True)
            UserRole.objects.create(user=u, role=Role.objects.get(name="STUDENT"),
                                    is_active=True, is_primary=True)
            p = LearnerProfile.objects.create(account=u, display_name=name,
                                              is_default=True)
            Enrollment.objects.create(user=u, learner_profile=p, course=cls.course,
                                      batch=batch, status=Enrollment.STATUS_ACTIVE)
            return u

        cls.morning_u = learner("aud_m", cls.morning)
        cls.evening_u = learner("aud_e", cls.evening)
        cls.unplaced_u = learner("aud_u", None)

    def _session(self, batch, **kw):
        now = timezone.now()
        return LiveSession.objects.create(
            course=self.course, subject=self.subject, batch=batch,
            title=kw.get("title", "Class"), created_by=self.teacher,
            room_name=f"room-{uuid.uuid4()}",
            start_time=now + timedelta(days=1),
            end_time=now + timedelta(days=1, hours=1),
            status=LiveSession.STATUS_SCHEDULED,
        )

    def _told(self, session):
        return set(Activity.objects.filter(object_id=session.id)
                   .values_list("user_id", flat=True))

    def test_batch_class_notifies_only_that_batch(self):
        s = self._session(self.evening)
        self.assertEqual(self._told(s), {self.evening_u.id})

    def test_course_wide_class_notifies_everyone(self):
        s = self._session(None)
        self.assertEqual(self._told(s),
                         {self.morning_u.id, self.evening_u.id, self.unplaced_u.id})

    def _teacher(self):
        c = APIClient()
        c.force_authenticate(user=self.teacher, token={"context": "teacher"})
        return c

    def test_cancel_notifies_the_batch(self):
        s = self._session(self.evening)
        with self.captureOnCommitCallbacks(execute=True):
            r = self._teacher().post(f"/api/livestream/sessions/{s.id}/cancel/")
        self.assertEqual(r.status_code, 200, r.content)
        told = set(Notification.objects.filter(verb="livestream.cancelled")
                   .values_list("recipient_id", flat=True))
        self.assertEqual(told, {self.evening_u.id})

    def test_reschedule_notifies_only_when_time_moves(self):
        s = self._session(self.morning)
        url = f"/api/livestream/sessions/{s.id}/reschedule/"
        with self.captureOnCommitCallbacks(execute=True):
            r = self._teacher().patch(url, {"title": "Renamed"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(Notification.objects.filter(verb="livestream.rescheduled").exists())

        new_start = s.start_time + timedelta(hours=2)
        with self.captureOnCommitCallbacks(execute=True):
            r = self._teacher().patch(url, {
                "start_time": new_start.isoformat(),
                "end_time": (new_start + timedelta(hours=1)).isoformat(),
            }, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        told = set(Notification.objects.filter(verb="livestream.rescheduled")
                   .values_list("recipient_id", flat=True))
        self.assertEqual(told, {self.morning_u.id})

    def _consumer_sees(self, user, batch_id):
        c = CourseSessionConsumer()
        c.user, c.course_id = user, str(self.course.id)
        c.visible_batches = c._visible_batches()
        c.send = AsyncMock()
        async_to_sync(c.session_list_update)({
            "type": "session_list_update", "data": {"id": "x"},
            "batch_id": batch_id,
        })
        return c.send.called

    def test_list_socket_drops_other_batches(self):
        ev = str(self.evening.id)
        self.assertTrue(self._consumer_sees(self.evening_u, ev))
        self.assertFalse(self._consumer_sees(self.morning_u, ev))
        self.assertFalse(self._consumer_sees(self.unplaced_u, ev))
        self.assertTrue(self._consumer_sees(self.teacher, ev))
        self.assertTrue(self._consumer_sees(self.unplaced_u, None))


class SubjectTeachersTests(TestCase):
    """sessions_app.subject_teachers: null teacher → 500, and the
    course-wide + batch row pair listed every teacher twice."""

    def test_dedupes_and_skips_empty_rows(self):
        Role.objects.get_or_create(name="STUDENT")
        t = User.objects.create_user(username="st_t", email="st_t@t.com", password="x")
        course = Course.objects.create(title="NEET")
        subject = Subject.objects.create(course=course, name="Biology")
        batch = Batch.objects.create(course=course, name="B", code="STB")
        TeachingAssignment.objects.create(subject=subject, teacher=t, batch=None, is_active=True)
        TeachingAssignment.objects.create(subject=subject, teacher=t, batch=batch, is_active=True)
        other = Subject.objects.create(course=course, name="Biology 2")
        TeachingAssignment.objects.create(subject=other, teacher=None, batch=None, is_active=True)

        u = User.objects.create_user(username="st_s", email="st_s@t.com", password="x")
        p = LearnerProfile.objects.create(account=u, display_name="s", is_default=True)
        Enrollment.objects.create(user=u, learner_profile=p, course=course,
                                  status=Enrollment.STATUS_ACTIVE)
        c = APIClient()
        c.force_authenticate(user=u, token={"context": "learner", "active_profile": str(p.id)})

        r = c.get(f"/api/sessions/subjects/{subject.id}/teachers/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([row["id"] for row in r.data], [str(t.id)])

        r = c.get(f"/api/sessions/subjects/{other.id}/teachers/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data, [])
