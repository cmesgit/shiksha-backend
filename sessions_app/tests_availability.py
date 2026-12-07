"""Private-session weekly availability (2026-12-08 audit: the teacher page
posted to a route that never existed and still said "saved")."""
from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import LearnerProfile, Role, TeacherAvailability, UserRole
from courses.models import Course, Subject, TeachingAssignment
from enrollments.models import Enrollment

User = get_user_model()


def next_weekday(wd):
    d = date.today() + timedelta(days=1)
    while d.weekday() != wd:
        d += timedelta(days=1)
    return d


class AvailabilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        t_role, _ = Role.objects.get_or_create(name="TEACHER")
        s_role, _ = Role.objects.get_or_create(name="STUDENT")
        cls.teacher = User.objects.create_user(username="av_t", email="av_t@t.com", password="x")
        UserRole.objects.create(user=cls.teacher, role=t_role, is_active=True, is_primary=True)
        cls.course = Course.objects.create(title="Class 10")
        cls.subject = Subject.objects.create(course=cls.course, name="Physics")
        TeachingAssignment.objects.create(subject=cls.subject, teacher=cls.teacher,
                                          batch=None, is_active=True)
        cls.student = User.objects.create_user(username="av_s", email="av_s@t.com",
                                               password="x", is_verified=True)
        UserRole.objects.create(user=cls.student, role=s_role, is_active=True, is_primary=True)
        cls.profile = LearnerProfile.objects.create(account=cls.student, display_name="S",
                                                    is_default=True)
        Enrollment.objects.create(user=cls.student, learner_profile=cls.profile,
                                  course=cls.course, status=Enrollment.STATUS_ACTIVE)

    def teacher_client(self):
        c = APIClient(); c.force_authenticate(self.teacher, token={"context": "teacher"}); return c

    def student_client(self):
        c = APIClient()
        c.force_authenticate(self.student, token={"context": "learner",
                                                  "active_profile": str(self.profile.id)})
        return c

    def request(self, d, t, minutes=60):
        return self.student_client().post("/api/sessions/request/", {
            "teacher_id": str(self.teacher.id), "subject_id": str(self.subject.id),
            "scheduled_date": str(d), "scheduled_time": t,
            "duration_minutes": minutes, "session_type": "one_on_one", "group_strength": 1,
        }, format="json")

    def test_save_and_read_back(self):
        c = self.teacher_client()
        self.assertEqual(c.get("/api/sessions/teacher/availability/").data, {})
        r = c.post("/api/sessions/teacher/availability/",
                   {"Mon": ["10:00", "09:00"], "Tue": []}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(c.get("/api/sessions/teacher/availability/").data,
                         {"Mon": ["09:00", "10:00"]})

    def test_rejects_bad_input_and_students(self):
        c = self.teacher_client()
        self.assertEqual(c.post("/api/sessions/teacher/availability/",
                                {"Funday": ["09:00"]}, format="json").status_code, 400)
        self.assertEqual(c.post("/api/sessions/teacher/availability/",
                                {"Mon": ["03:00"]}, format="json").status_code, 400)
        r = self.student_client().get("/api/sessions/teacher/availability/")
        self.assertEqual(r.status_code, 403)

    def test_no_availability_means_no_restriction(self):
        r = self.request(next_weekday(2), "07:00")
        self.assertEqual(r.status_code, 201, r.content)

    def test_request_must_fall_inside_selected_hours(self):
        TeacherAvailability.objects.create(teacher=self.teacher,
                                           slots={"Mon": ["09:00", "10:00"]})
        mon = next_weekday(0)
        self.assertEqual(self.request(mon, "09:30", 60).status_code, 201)
        r = self.request(mon, "10:30", 60)        # runs into 11:00, not selected
        self.assertEqual(r.status_code, 400)
        self.assertIn("09:00, 10:00", r.data["error"])
        r = self.request(next_weekday(1), "09:00")  # Tuesday: none
        self.assertEqual(r.status_code, 400)
        self.assertIn("Tuesday", r.data["error"])

    def test_covers_unit(self):
        a = TeacherAvailability(teacher=self.teacher, slots={"Sat": ["20:00"]})
        sat = next_weekday(5)
        self.assertTrue(a.covers(sat, time(20, 0), 60))
        self.assertFalse(a.covers(sat, time(20, 30), 60))
