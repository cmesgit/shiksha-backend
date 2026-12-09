"""Tests for the Skill Dev cancellation and penalty policy (skills/cancellation.py)."""
import datetime

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import LearnerProfile, Role, TeacherProfile, User, UserRole

from . import cancellation as policy
from .models import ExpertProfile, SkillSession

H = datetime.timedelta(hours=1)


class CancellationPolicyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        teacher_role = Role.objects.create(name="TEACHER")
        student_role = Role.objects.create(name="STUDENT")
        cls.teacher_user = User.objects.create_user(username="cp_t", email="cp_t@test.com", password="x")
        UserRole.objects.create(user=cls.teacher_user, role=teacher_role, is_active=True, is_primary=True)
        tp = TeacherProfile.objects.create(user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST)
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=tp, headline="Guitar", is_listed=True, cancel_notice_hours=12,
            availability_slots={"open": ["0-1", "1-1", "2-1"], "booked": ["0-1"]},
        )
        cls.learner_user = User.objects.create_user(username="cp_l", email="cp_l@test.com", password="x")
        UserRole.objects.create(user=cls.learner_user, role=student_role, is_active=True, is_primary=True)
        cls.learner = LearnerProfile.objects.create(
            account=cls.learner_user, display_name="CP Learner", first_name="CP", last_name="L", is_default=True,
        )

    def setUp(self):
        self.expert.refresh_from_db()
        self.expert.availability_slots = {"open": ["0-1", "1-1", "2-1"], "booked": ["0-1"]}
        self.expert.save(update_fields=["availability_slots"])

    # ── helpers ──────────────────────────────────────────────────────────
    def learner_client(self):
        c = APIClient()
        c.force_authenticate(user=self.learner_user, token={"active_profile": str(self.learner.id)})
        return c

    def teacher_client(self):
        c = APIClient()
        c.force_authenticate(user=self.teacher_user)
        return c

    def session(self, starts_in, status=SkillSession.STATUS_CONFIRMED, **kw):
        return SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner, contact_mode="session",
            slot_key="0-1", status=status, scheduled_for=timezone.now() + starts_in, **kw,
        )

    def mark(self, party, days_ago=1, waived=False):
        s = self.session(-datetime.timedelta(days=days_ago), status=SkillSession.STATUS_CANCELLED)
        s.penalty_party = party
        s.penalty_kind = SkillSession.PENALTY_LATE_CANCEL
        s.penalty_at = timezone.now() - datetime.timedelta(days=days_ago)
        s.penalty_waived = waived
        s.save()
        return s

    # ── learner cancels ──────────────────────────────────────────────────
    def test_preview_says_free_outside_the_window(self):
        s = self.session(48 * H)
        r = self.learner_client().get(f"/api/skill/sessions/{s.id}/cancel/")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.data["late_if_cancelled"])
        self.assertEqual(r.data["notice_hours"], 12)
        self.assertTrue(r.data["can_reschedule"])

    def test_free_cancel_of_a_confirmed_session(self):
        s = self.session(48 * H, payment_status=SkillSession.PAYMENT_PAID)
        r = self.learner_client().post(f"/api/skill/sessions/{s.id}/cancel/", {"reason": "Exam"})
        self.assertEqual(r.status_code, 200)
        s.refresh_from_db()
        self.assertEqual(s.status, SkillSession.STATUS_CANCELLED)
        self.assertEqual(s.cancelled_by, SkillSession.CANCELLED_BY_LEARNER)
        self.assertEqual(s.cancel_reason, "Exam")
        self.assertFalse(s.late_cancel)
        self.assertEqual(s.penalty_party, "")
        # paid + free cancellation -> the teacher owes it back
        self.assertTrue(s.refund_due)
        self.expert.refresh_from_db()
        self.assertNotIn("0-1", self.expert.availability_slots["booked"])

    def test_late_cancel_is_a_learner_mark_and_no_refund(self):
        s = self.session(3 * H, payment_status=SkillSession.PAYMENT_PAID)
        r = self.learner_client().post(f"/api/skill/sessions/{s.id}/cancel/")
        self.assertEqual(r.status_code, 200)
        s.refresh_from_db()
        self.assertTrue(s.late_cancel)
        self.assertEqual(s.penalty_party, SkillSession.PENALTY_LEARNER)
        self.assertEqual(s.penalty_kind, SkillSession.PENALTY_LATE_CANCEL)
        self.assertFalse(s.refund_due)

    def test_the_teachers_own_window_decides(self):
        self.expert.cancel_notice_hours = 48
        self.expert.save(update_fields=["cancel_notice_hours"])
        s = self.session(24 * H)
        self.assertTrue(policy.is_late(s))
        self.expert.cancel_notice_hours = 12
        self.expert.save(update_fields=["cancel_notice_hours"])

    def test_a_request_is_never_late(self):
        s = self.session(1 * H, status=SkillSession.STATUS_REQUESTED)
        r = self.learner_client().post(f"/api/skill/sessions/{s.id}/cancel/")
        self.assertEqual(r.status_code, 200)
        s.refresh_from_db()
        self.assertFalse(s.late_cancel)
        self.assertEqual(s.penalty_party, "")

    def test_cannot_cancel_after_the_start_time(self):
        s = self.session(-5 * datetime.timedelta(minutes=1))
        r = self.learner_client().post(f"/api/skill/sessions/{s.id}/cancel/")
        self.assertEqual(r.status_code, 409)

    # ── free reschedule ──────────────────────────────────────────────────
    def test_reschedule_moves_the_slot_once(self):
        s = self.session(3 * H)
        c = self.learner_client()
        r = c.post(f"/api/skill/sessions/{s.id}/reschedule/", {"slot_key": "1-1"})
        self.assertEqual(r.status_code, 200, r.data)
        s.refresh_from_db()
        self.assertEqual(s.slot_key, "1-1")
        self.assertTrue(s.learner_rescheduled)
        self.assertEqual(s.penalty_party, "")
        self.expert.refresh_from_db()
        self.assertIn("1-1", self.expert.availability_slots["booked"])
        self.assertNotIn("0-1", self.expert.availability_slots["booked"])
        r = c.post(f"/api/skill/sessions/{s.id}/reschedule/", {"slot_key": "2-1"})
        self.assertEqual(r.status_code, 409)

    def test_reschedule_refuses_a_taken_slot(self):
        s = self.session(48 * H)
        r = self.learner_client().post(f"/api/skill/sessions/{s.id}/reschedule/", {"slot_key": "9-9"})
        self.assertEqual(r.status_code, 400)

    # ── teacher cancels ──────────────────────────────────────────────────
    def test_teacher_cancel_outside_window_no_strike_but_refund(self):
        s = self.session(48 * H, payment_status=SkillSession.PAYMENT_PAID)
        r = self.teacher_client().post(f"/api/skill/teacher/sessions/{s.id}/decline/", {"reason": "Ill"})
        self.assertEqual(r.status_code, 200)
        s.refresh_from_db()
        self.assertEqual(s.cancelled_by, SkillSession.CANCELLED_BY_EXPERT)
        self.assertEqual(s.penalty_party, "")
        self.assertTrue(s.refund_due)

    def test_teacher_late_cancel_is_a_strike(self):
        s = self.session(2 * H)
        self.teacher_client().post(f"/api/skill/teacher/sessions/{s.id}/decline/")
        s.refresh_from_db()
        self.assertTrue(s.late_cancel)
        self.assertEqual(s.penalty_party, SkillSession.PENALTY_EXPERT)

    def test_teacher_declining_a_request_is_not_a_strike(self):
        s = self.session(2 * H, status=SkillSession.STATUS_REQUESTED)
        self.teacher_client().post(f"/api/skill/teacher/sessions/{s.id}/decline/")
        s.refresh_from_db()
        self.assertEqual(s.status, SkillSession.STATUS_DECLINED)
        self.assertEqual(s.penalty_party, "")

    # ── no-shows ─────────────────────────────────────────────────────────
    def test_learner_reports_teacher_no_show(self):
        s = self.session(-30 * datetime.timedelta(minutes=1), payment_status=SkillSession.PAYMENT_PAID)
        r = self.learner_client().post(f"/api/skill/sessions/{s.id}/report-no-show/")
        self.assertEqual(r.status_code, 200, r.data)
        s.refresh_from_db()
        self.assertTrue(s.teacher_no_show)
        self.assertEqual(s.status, SkillSession.STATUS_LAPSED)
        self.assertEqual(s.penalty_party, SkillSession.PENALTY_EXPERT)
        self.assertTrue(s.refund_due)

    def test_cannot_report_teacher_no_show_too_early_or_if_started(self):
        early = self.session(-5 * datetime.timedelta(minutes=1))
        self.assertEqual(
            self.learner_client().post(f"/api/skill/sessions/{early.id}/report-no-show/").status_code, 409)
        held = self.session(-60 * datetime.timedelta(minutes=1), started_at=timezone.now() - H)
        self.assertEqual(
            self.learner_client().post(f"/api/skill/sessions/{held.id}/report-no-show/").status_code, 409)

    def test_teacher_reported_learner_no_show_is_a_learner_mark_once(self):
        s = self.session(-2 * H)
        c = self.teacher_client()
        c.post(f"/api/skill/teacher/sessions/{s.id}/report-no-show/")
        s.refresh_from_db()
        first = s.penalty_at
        self.assertEqual(s.penalty_party, SkillSession.PENALTY_LEARNER)
        c.post(f"/api/skill/teacher/sessions/{s.id}/report-no-show/")
        s.refresh_from_db()
        self.assertEqual(s.penalty_at, first)

    # ── refunds ──────────────────────────────────────────────────────────
    def test_refund_received(self):
        s = self.session(48 * H, status=SkillSession.STATUS_CANCELLED, refund_due=True)
        r = self.learner_client().post(f"/api/skill/sessions/{s.id}/refund-received/")
        self.assertEqual(r.status_code, 200)
        s.refresh_from_db()
        self.assertIsNotNone(s.refund_received_at)
        other = self.session(48 * H, status=SkillSession.STATUS_CANCELLED)
        self.assertEqual(
            self.learner_client().post(f"/api/skill/sessions/{other.id}/refund-received/").status_code, 409)

    # ── standing ─────────────────────────────────────────────────────────
    def test_three_learner_marks_pause_booking(self):
        for d in (10, 5, 2):
            self.mark(SkillSession.PENALTY_LEARNER, days_ago=d)
        st = policy.learner_standing(self.learner)
        self.assertEqual(st["marks"], 3)
        self.assertIsNotNone(st["paused_until"])
        r = self.learner_client().post("/api/skill/payments/create-order/",
                                       {"teacherId": str(self.expert.id)}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.data["code"], "booking_paused")

    def test_pause_lifts_seven_days_after_the_latest_mark(self):
        for d in (20, 15, 9):
            self.mark(SkillSession.PENALTY_LEARNER, days_ago=d)
        self.assertIsNone(policy.learner_standing(self.learner)["paused_until"])

    def test_waived_marks_do_not_count(self):
        for d in (3, 2):
            self.mark(SkillSession.PENALTY_LEARNER, days_ago=d)
        self.mark(SkillSession.PENALTY_LEARNER, days_ago=1, waived=True)
        self.assertIsNone(policy.learner_standing(self.learner)["paused_until"])

    def test_teacher_strikes_warn_then_hide_from_directory(self):
        self.mark(SkillSession.PENALTY_EXPERT, days_ago=4)
        self.mark(SkillSession.PENALTY_EXPERT, days_ago=3)
        st = policy.teacher_standing(self.expert)
        self.assertTrue(st["cancels_often"])
        self.assertIsNone(st["hidden_until"])
        ids = lambda: {e.id for e in policy.exclude_hidden(policy.annotate_strikes(ExpertProfile.objects.all()))}
        self.assertIn(self.expert.id, ids())
        self.mark(SkillSession.PENALTY_EXPERT, days_ago=1)
        self.assertIsNotNone(policy.teacher_standing(self.expert)["hidden_until"])
        self.assertNotIn(self.expert.id, ids())

    def test_profile_payload_carries_the_policy(self):
        r = APIClient().get(f"/api/skill/teachers/{self.expert.id}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["cancel_notice_hours"], 12)
        self.assertIn("cancels_often", r.data)

    def test_teacher_can_set_the_window(self):
        r = self.teacher_client().patch("/api/skill/teacher/profile/", {"cancel_notice_hours": 24}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.expert.refresh_from_db()
        self.assertEqual(self.expert.cancel_notice_hours, 24)
        r = self.teacher_client().patch("/api/skill/teacher/profile/", {"cancel_notice_hours": 5}, format="json")
        self.assertEqual(r.status_code, 400)
        self.expert.cancel_notice_hours = 12
        self.expert.save(update_fields=["cancel_notice_hours"])
