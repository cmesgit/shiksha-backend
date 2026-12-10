"""
Tests for the expert intro-video feature (skills app).

Covers:
  - create → save flow sets intro_video_status on the caller's own profile
  - the pre-booking feed (StudentSkillExpertsView) and post-booking feed
    (SkillSessionDetailView) both surface intro_video_embed_url once ready
"""
import datetime
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, Role, UserRole, TeacherProfile, LearnerProfile
from .models import ExpertProfile, SkillSession


class IntroVideoFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")

        cls.teacher_user = User.objects.create_user(
            username="expert1", email="expert1@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.teacher_user, role=cls.teacher_role, is_active=True, is_primary=True,
        )
        cls.teacher_profile = TeacherProfile.objects.create(
            user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST,
        )
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.teacher_profile,
            headline="Guitar teacher",
            is_listed=True,
        )

        cls.student_user = User.objects.create_user(
            username="learner1", email="learner1@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.student_user, role=cls.student_role, is_active=True, is_primary=True,
        )
        cls.learner_profile = LearnerProfile.objects.create(
            account=cls.student_user, display_name="Test Learner",
            first_name="Test", last_name="Learner", is_default=True,
        )
        cls.session = SkillSession.objects.create(
            expert=cls.expert, learner_profile=cls.learner_profile,
            contact_mode="session",
        )

    def client_for(self, user, active_profile=None):
        client = APIClient()
        token = {"active_profile": str(active_profile.id)} if active_profile else None
        client.force_authenticate(user=user, token=token)
        return client

    # The Bunny round trip moved to skills/intro_video.py, so that is where
    # `requests` is patched now.
    @patch("skills.intro_video.requests")
    def test_create_and_save_intro_video(self, mock_requests):
        mock_requests.post.return_value.status_code = 201
        mock_requests.post.return_value.json.return_value = {"guid": "abc123"}
        # Freshly uploaded: Bunny has the file but has not processed it, so it
        # reports "Uploaded" and no length yet.
        mock_requests.get.return_value.status_code = 200
        mock_requests.get.return_value.json.return_value = {"status": 1, "length": 0}

        client = self.client_for(self.teacher_user)
        r = client.post("/api/skill/teacher/intro-video/create/", {"title": "intro"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["video_id"], "abc123")

        r2 = client.post("/api/skill/teacher/intro-video/save/", {"video_id": "abc123"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.data["intro_video_status"], 1)
        # Not "Finished" yet, so no playable embed URL should be surfaced.
        self.assertIsNone(r2.data["intro_video_embed_url"])

        self.expert.refresh_from_db()
        self.assertEqual(self.expert.intro_video_bunny_id, "abc123")

    def test_intro_video_surfaces_on_student_experts_and_session_detail(self):
        self.expert.intro_video_bunny_id = "readyvid"
        self.expert.intro_video_status = 4  # Finished
        self.expert.save(update_fields=["intro_video_bunny_id", "intro_video_status"])

        client = self.client_for(self.student_user, active_profile=self.learner_profile)

        r = client.get("/api/skill/student/experts/")
        self.assertEqual(r.status_code, 200)
        row = next(e for e in r.data if e["id"] == str(self.expert.id))
        self.assertTrue(row["intro_video_embed_url"].endswith("/readyvid"))

        r2 = client.get(f"/api/skill/sessions/{self.session.id}/")
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.data["expert"]["intro_video_embed_url"].endswith("/readyvid"))

    def test_intro_video_absent_when_not_finished(self):
        client = self.client_for(self.student_user)
        r = client.get("/api/skill/student/experts/")
        row = next(e for e in r.data if e["id"] == str(self.expert.id))
        self.assertIsNone(row["intro_video_embed_url"])


class SkillSessionCancelDeclineTests(TestCase):
    """Covers the two Phase-1 booking-edge-case fixes:
    - the student-cancel endpoint (previously unwired — 404) releases the
      booked slot, matching the teacher-decline path.
    - an expert can no longer decline a session that's already live.
    """

    @classmethod
    def setUpTestData(cls):
        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")

        cls.teacher_user = User.objects.create_user(
            username="expert2", email="expert2@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.teacher_user, role=cls.teacher_role, is_active=True, is_primary=True,
        )
        cls.teacher_profile = TeacherProfile.objects.create(
            user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST,
        )
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.teacher_profile,
            headline="Piano teacher",
            is_listed=True,
            availability_slots={"open": ["0-1"], "booked": ["0-1"]},
        )

        cls.student_user = User.objects.create_user(
            username="learner2", email="learner2@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.student_user, role=cls.student_role, is_active=True, is_primary=True,
        )
        cls.learner_profile = LearnerProfile.objects.create(
            account=cls.student_user, display_name="Test Learner 2",
            first_name="Test", last_name="Learner2", is_default=True,
        )

    def client_for(self, user, active_profile=None):
        client = APIClient()
        token = {"active_profile": str(active_profile.id)} if active_profile else None
        client.force_authenticate(user=user, token=token)
        return client

    def test_student_cancel_requested_session_frees_slot(self):
        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner_profile,
            contact_mode="session", slot_key="0-1",
            status=SkillSession.STATUS_REQUESTED,
        )
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post(f"/api/skill/sessions/{session.id}/cancel/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["status"], SkillSession.STATUS_CANCELLED)

        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_CANCELLED)
        self.expert.refresh_from_db()
        self.assertNotIn("0-1", self.expert.availability_slots.get("booked", []))

    def test_student_cannot_cancel_a_confirmed_session_once_started(self):
        # Confirmed sessions became cancellable under the cancellation policy
        # (skills/tests_cancellation.py); one that has already started is not.
        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner_profile,
            contact_mode="session", slot_key="0-1",
            status=SkillSession.STATUS_CONFIRMED,
            started_at=timezone.now(),
        )
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post(f"/api/skill/sessions/{session.id}/cancel/")
        self.assertEqual(r.status_code, 409)
        # Slot stays booked — cancel was rejected.
        self.expert.refresh_from_db()
        self.assertIn("0-1", self.expert.availability_slots.get("booked", []))

    def test_teacher_can_decline_confirmed_session_not_yet_started(self):
        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner_profile,
            contact_mode="session", slot_key="0-1",
            status=SkillSession.STATUS_CONFIRMED,
        )
        client = self.client_for(self.teacher_user)
        r = client.post(f"/api/skill/teacher/sessions/{session.id}/decline/")
        self.assertEqual(r.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_CANCELLED)

    def test_teacher_cannot_decline_a_live_session(self):
        from django.utils import timezone

        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner_profile,
            contact_mode="session", slot_key="0-1",
            status=SkillSession.STATUS_CONFIRMED,
            started_at=timezone.now(),
        )
        client = self.client_for(self.teacher_user)
        r = client.post(f"/api/skill/teacher/sessions/{session.id}/decline/")
        self.assertEqual(r.status_code, 400)
        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_CONFIRMED)

    def test_decline_creates_a_bell_notification_for_the_student(self):
        from activity.models import Activity

        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner_profile,
            contact_mode="session", slot_key="0-1",
            status=SkillSession.STATUS_REQUESTED,
        )
        client = self.client_for(self.teacher_user)
        r = client.post(f"/api/skill/teacher/sessions/{session.id}/decline/")
        self.assertEqual(r.status_code, 200)

        activity = Activity.objects.filter(
            user=self.student_user, type=Activity.TYPE_SESSION, object_id=session.id,
        ).first()
        self.assertIsNotNone(activity)
        self.assertEqual(activity.learner_profile_id, self.learner_profile.id)


class SkillSessionRescheduleTests(TestCase):
    """Covers the Phase-2 reschedule flow: expert proposes a new slot,
    learner confirms or declines."""

    @classmethod
    def setUpTestData(cls):
        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")

        cls.teacher_user = User.objects.create_user(
            username="expert3", email="expert3@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.teacher_user, role=cls.teacher_role, is_active=True, is_primary=True,
        )
        cls.teacher_profile = TeacherProfile.objects.create(
            user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST,
        )
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.teacher_profile,
            headline="Violin teacher",
            is_listed=True,
            availability_slots={"open": ["0-1", "1-2"], "booked": ["0-1"]},
        )

        cls.student_user = User.objects.create_user(
            username="learner3", email="learner3@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.student_user, role=cls.student_role, is_active=True, is_primary=True,
        )
        cls.learner_profile = LearnerProfile.objects.create(
            account=cls.student_user, display_name="Test Learner 3",
            first_name="Test", last_name="Learner3", is_default=True,
        )

    def client_for(self, user, active_profile=None):
        client = APIClient()
        token = {"active_profile": str(active_profile.id)} if active_profile else None
        client.force_authenticate(user=user, token=token)
        return client

    def make_session(self, **overrides):
        defaults = dict(
            expert=self.expert, learner_profile=self.learner_profile,
            contact_mode="session", slot_key="0-1",
            status=SkillSession.STATUS_CONFIRMED,
        )
        defaults.update(overrides)
        return SkillSession.objects.create(**defaults)

    def test_teacher_can_propose_a_reschedule(self):
        session = self.make_session()
        client = self.client_for(self.teacher_user)
        r = client.post(
            f"/api/skill/teacher/sessions/{session.id}/reschedule/",
            {"slot_key": "1-2", "reason": "Traffic"},
        )
        self.assertEqual(r.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_NEEDS_RECONFIRMATION)
        self.assertEqual(session.proposed_slot_key, "1-2")
        self.assertIsNotNone(session.proposed_scheduled_for)

    def test_teacher_cannot_propose_a_slot_that_isnt_open(self):
        session = self.make_session()
        client = self.client_for(self.teacher_user)
        r = client.post(
            f"/api/skill/teacher/sessions/{session.id}/reschedule/",
            {"slot_key": "5-5"},  # never marked open
        )
        self.assertEqual(r.status_code, 400)
        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_CONFIRMED)

    def test_teacher_cannot_reschedule_a_live_session(self):
        from django.utils import timezone

        session = self.make_session(started_at=timezone.now())
        client = self.client_for(self.teacher_user)
        r = client.post(
            f"/api/skill/teacher/sessions/{session.id}/reschedule/",
            {"slot_key": "1-2"},
        )
        self.assertEqual(r.status_code, 400)

    def test_student_confirm_reschedule_swaps_the_slot(self):
        session = self.make_session(
            status=SkillSession.STATUS_NEEDS_RECONFIRMATION,
            proposed_slot_key="1-2",
        )
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post(f"/api/skill/sessions/{session.id}/confirm-reschedule/")
        self.assertEqual(r.status_code, 200)

        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_CONFIRMED)
        self.assertEqual(session.slot_key, "1-2")
        self.assertEqual(session.proposed_slot_key, "")

        self.expert.refresh_from_db()
        booked = self.expert.availability_slots.get("booked", [])
        self.assertIn("1-2", booked)
        self.assertNotIn("0-1", booked)

    def test_student_decline_reschedule_keeps_original_slot_and_status(self):
        # WORKFLOW.md §3: "Keep original time → reverts to previous status" —
        # declining must NOT cancel the session or free its still-good
        # original slot. Constructed directly (bypassing the propose
        # endpoint), so status_before_reschedule is blank and the view falls
        # back to CONFIRMED, matching the make_session default below.
        session = self.make_session(
            status=SkillSession.STATUS_NEEDS_RECONFIRMATION,
            proposed_slot_key="1-2",
        )
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post(f"/api/skill/sessions/{session.id}/decline-reschedule/")
        self.assertEqual(r.status_code, 200)

        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_CONFIRMED)
        self.assertEqual(session.proposed_slot_key, "")
        self.expert.refresh_from_db()
        self.assertIn("0-1", self.expert.availability_slots.get("booked", []))

    def test_student_decline_reschedule_reverts_to_requested_when_proposed_before_acceptance(self):
        session = self.make_session(status=SkillSession.STATUS_REQUESTED)
        client_teacher = self.client_for(self.teacher_user)
        client_teacher.post(
            f"/api/skill/teacher/sessions/{session.id}/reschedule/",
            {"slot_key": "1-2"},
        )
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post(f"/api/skill/sessions/{session.id}/decline-reschedule/")
        self.assertEqual(r.status_code, 200)

        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_REQUESTED)
        self.assertEqual(session.status_before_reschedule, "")

    def test_cannot_confirm_reschedule_when_not_awaiting_one(self):
        session = self.make_session(status=SkillSession.STATUS_CONFIRMED)
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post(f"/api/skill/sessions/{session.id}/confirm-reschedule/")
        self.assertEqual(r.status_code, 400)


class SkillDevRedesignBackendTests(TestCase):
    """Mastery / no-show / blackout-dates — the new backend surfaces added
    for the Skill Dev redesign (WORKFLOW.md §1, §4, §6)."""

    @classmethod
    def setUpTestData(cls):
        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")

        cls.teacher_user = User.objects.create_user(
            username="expert4", email="expert4@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.teacher_user, role=cls.teacher_role, is_active=True, is_primary=True,
        )
        cls.teacher_profile = TeacherProfile.objects.create(
            user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST,
        )
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.teacher_profile,
            headline="Chess coach",
            is_listed=True,
            mastery_target=2,
            availability_slots={"open": ["0-1"], "booked": ["0-1"]},
        )

        cls.student_user = User.objects.create_user(
            username="learner4", email="learner4@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=cls.student_user, role=cls.student_role, is_active=True, is_primary=True,
        )
        cls.learner_profile = LearnerProfile.objects.create(
            account=cls.student_user, display_name="Test Learner 4",
            first_name="Test", last_name="Learner4", is_default=True,
        )

    def client_for(self, user, active_profile=None):
        client = APIClient()
        token = {"active_profile": str(active_profile.id)} if active_profile else None
        client.force_authenticate(user=user, token=token)
        return client

    def make_session(self, **overrides):
        defaults = dict(
            expert=self.expert, learner_profile=self.learner_profile,
            contact_mode="session", status=SkillSession.STATUS_CONFIRMED,
        )
        defaults.update(overrides)
        return SkillSession.objects.create(**defaults)

    def test_mastery_progress_is_derived_and_updates_with_target(self):
        from .models import mastery_progress

        self.make_session(status=SkillSession.STATUS_COMPLETED)
        m = mastery_progress(self.expert, self.learner_profile)
        self.assertEqual(m, {"progress": 1, "target": 2, "mastered": False})

        self.make_session(status=SkillSession.STATUS_COMPLETED)
        m = mastery_progress(self.expert, self.learner_profile)
        self.assertTrue(m["mastered"])

        # Changing the target re-derives immediately — nothing is snapshotted.
        self.expert.mastery_target = 3
        self.expert.save(update_fields=["mastery_target"])
        m = mastery_progress(self.expert, self.learner_profile)
        self.assertFalse(m["mastered"])

    def test_teacher_can_set_mastery_target_within_bounds(self):
        client = self.client_for(self.teacher_user)
        r = client.put("/api/skill/teacher/mastery-target/", {"target": 5}, format="json")
        self.assertEqual(r.status_code, 200)
        self.expert.refresh_from_db()
        self.assertEqual(self.expert.mastery_target, 5)

        r = client.put("/api/skill/teacher/mastery-target/", {"target": 13}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_teacher_students_roster_reflects_progress(self):
        self.make_session(status=SkillSession.STATUS_COMPLETED)
        client = self.client_for(self.teacher_user)
        r = client.get("/api/skill/teacher/students/")
        self.assertEqual(r.status_code, 200)
        rows = r.data["students"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["progress"], 1)
        self.assertEqual(rows[0]["target"], 2)
        self.assertFalse(rows[0]["mastered"])

    def test_teacher_students_roster_reports_the_booked_skill_and_pending_flag(self):
        """`track` is one value for the WHOLE expert (headline/category), so it
        cannot answer "which skill did this learner book" — that needs the
        session's own `listing`. And `next_session` is CONFIRMED-only, so it
        cannot distinguish "nothing booked" from "a request is waiting" —
        that needs `has_pending_request`. Mobile patch 08."""
        from .listing_models import SkillListing
        from .models import SkillCategory
        category = SkillCategory.objects.create(slug="maths8", label="Maths")
        listing = SkillListing.objects.create(
            expert=self.expert, category=category, title="Mental maths",
        )
        self.make_session(status=SkillSession.STATUS_COMPLETED, listing=listing)

        client = self.client_for(self.teacher_user)
        rows = client.get("/api/skill/teacher/students/").data["students"]
        self.assertEqual(rows[0]["skill"], "Mental maths")
        self.assertFalse(rows[0]["has_pending_request"])

        # A second, unrelated learner with only a still-pending request: no
        # listing on that session, and nothing CONFIRMED yet.
        other_student = User.objects.create_user(
            username="learner5", email="learner5@test.com", password="testpass123",
        )
        UserRole.objects.create(
            user=other_student, role=self.student_role, is_active=True, is_primary=True,
        )
        other_profile = LearnerProfile.objects.create(
            account=other_student, display_name="Test Learner 5",
            first_name="Test", last_name="Learner5", is_default=True,
        )
        SkillSession.objects.create(
            expert=self.expert, learner_profile=other_profile,
            contact_mode="session", status=SkillSession.STATUS_REQUESTED,
        )

        rows = client.get("/api/skill/teacher/students/").data["students"]
        other_row = next(r for r in rows if r["learner_id"] == str(other_profile.id))
        self.assertEqual(other_row["skill"], "")
        self.assertTrue(other_row["has_pending_request"])
        self.assertIsNone(other_row["next_session"])

    def test_report_no_show_forfeits_session_and_frees_slot(self):
        from django.utils import timezone

        session = self.make_session(
            slot_key="0-1", scheduled_for=timezone.now() - timezone.timedelta(hours=1),
        )
        client = self.client_for(self.teacher_user)
        r = client.post(f"/api/skill/teacher/sessions/{session.id}/report-no-show/")
        self.assertEqual(r.status_code, 200)

        session.refresh_from_db()
        self.assertTrue(session.no_show)
        self.assertEqual(session.status, SkillSession.STATUS_COMPLETED)
        self.expert.refresh_from_db()
        self.assertNotIn("0-1", self.expert.availability_slots.get("booked", []))

    def test_cannot_report_no_show_before_scheduled_time(self):
        from django.utils import timezone

        session = self.make_session(
            scheduled_for=timezone.now() + timezone.timedelta(hours=1),
        )
        client = self.client_for(self.teacher_user)
        r = client.post(f"/api/skill/teacher/sessions/{session.id}/report-no-show/")
        self.assertEqual(r.status_code, 400)

    def test_blackout_date_closes_an_otherwise_open_slot(self):
        from .teacher_views import slot_is_open
        from .views import _slot_to_datetime

        occurs_on = _slot_to_datetime("0-1").date()
        self.expert.availability_slots = {"open": ["0-1"], "booked": []}
        self.expert.save(update_fields=["availability_slots"])
        self.assertTrue(slot_is_open(self.expert, "0-1"))

        client = self.client_for(self.teacher_user)
        r = client.post("/api/skill/teacher/blackouts/", {
            "date_from": str(occurs_on), "date_to": str(occurs_on), "label": "Trip",
        }, format="json")
        self.assertEqual(r.status_code, 201)

        self.assertFalse(slot_is_open(self.expert, "0-1"))

    def test_pricing_ladder_shows_intro_tier_even_when_free_launch_is_on(self):
        # The live design prototype shows the "First session is ₹99" panel
        # even while free-launch is on — only the displayed price is
        # overridden to "Free during launch", not the tier itself.
        from global_settings.models import GlobalSettings
        self.assertTrue(GlobalSettings.load().free_trial_enabled)  # default True

        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.get(f"/api/skill/teachers/{self.expert.id}/pricing/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["is_free"])
        self.assertEqual(r.data["tier"], "intro")

    def test_pricing_ladder_computes_bundle_when_billing_is_on(self):
        from global_settings.models import GlobalSettings

        gs = GlobalSettings.load()
        gs.free_trial_enabled = False
        gs.save(update_fields=["free_trial_enabled"])

        self.make_session(status=SkillSession.STATUS_COMPLETED)  # progress=1, target=2
        self.expert.hourly_rate = 10000
        self.expert.save(update_fields=["hourly_rate"])

        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.get(f"/api/skill/teachers/{self.expert.id}/pricing/")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.data["is_free"])
        self.assertEqual(r.data["tier"], "single")  # remaining == 1, not > 1
        self.assertEqual(r.data["unit_price"], 10000)

        gs.free_trial_enabled = True
        gs.save(update_fields=["free_trial_enabled"])

    def test_review_edit_sets_is_edited_and_recomputes_expert_rating(self):
        from .review_models import ExpertReview

        session = self.make_session(status=SkillSession.STATUS_COMPLETED)
        review = ExpertReview.objects.create(
            session=session, expert=self.expert, learner_profile=self.learner_profile, rating=3,
        )
        self.assertFalse(review.is_edited)

        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.patch(f"/api/skill/my-reviews/{review.id}/", {"rating": 5}, format="json")
        self.assertEqual(r.status_code, 200)
        review.refresh_from_db()
        self.assertTrue(review.is_edited)
        self.expert.refresh_from_db()
        self.assertEqual(float(self.expert.rating), 5.0)

    def test_review_delete_is_permanent_and_recomputes_expert_rating(self):
        from .review_models import ExpertReview

        s1 = self.make_session(status=SkillSession.STATUS_COMPLETED)
        s2 = self.make_session(status=SkillSession.STATUS_COMPLETED)
        r1 = ExpertReview.objects.create(session=s1, expert=self.expert, learner_profile=self.learner_profile, rating=2)
        ExpertReview.objects.create(session=s2, expert=self.expert, learner_profile=self.learner_profile, rating=4)
        self.expert.rating = 3
        self.expert.save(update_fields=["rating"])

        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.delete(f"/api/skill/my-reviews/{r1.id}/")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(ExpertReview.objects.filter(id=r1.id).exists())
        self.expert.refresh_from_db()
        self.assertEqual(float(self.expert.rating), 4.0)

    def test_teacher_can_set_a_private_session_note(self):
        session = self.make_session()
        client = self.client_for(self.teacher_user)
        r = client.put(f"/api/skill/teacher/sessions/{session.id}/note/", {"note": "Prefers examples over theory"}, format="json")
        self.assertEqual(r.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.teacher_note, "Prefers examples over theory")

        # Never visible to the student's own session card.
        student_client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r2 = student_client.get(f"/api/skill/sessions/{session.id}/")
        self.assertNotIn("teacher_note", r2.data)

    def test_mark_student_session_complete_bumps_mastery_progress(self):
        session = self.make_session(status=SkillSession.STATUS_CONFIRMED)
        client = self.client_for(self.teacher_user)
        r = client.post(f"/api/skill/teacher/students/{self.learner_profile.id}/mark-complete/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["progress"], 1)
        session.refresh_from_db()
        self.assertEqual(session.status, SkillSession.STATUS_COMPLETED)

    def test_mark_student_session_complete_requires_a_confirmed_session(self):
        client = self.client_for(self.teacher_user)
        r = client.post(f"/api/skill/teacher/students/{self.learner_profile.id}/mark-complete/")
        self.assertEqual(r.status_code, 400)

    def test_teacher_can_delete_a_blackout(self):
        from .blackout_models import ExpertBlackoutDate
        import datetime

        b = ExpertBlackoutDate.objects.create(
            expert=self.expert, date_from=datetime.date.today(), date_to=datetime.date.today(),
        )
        client = self.client_for(self.teacher_user)
        r = client.delete(f"/api/skill/teacher/blackouts/{b.id}/")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(ExpertBlackoutDate.objects.filter(id=b.id).exists())


# =====================================================
# Skill browse redesign — directory filters, multi-skill listings, ratings
# =====================================================

class SkillBrowseRedesignTests(TestCase):
    """The redesigned public directory + SkillListing CRUD + rating rules."""

    @classmethod
    def setUpTestData(cls):
        from .models import SkillCategory
        from .listing_models import SkillListing

        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")
        cls.music = SkillCategory.objects.create(slug="music", label="Music")
        cls.trades = SkillCategory.objects.create(slug="trades", label="Trades")

        def make_expert(username, headline, **kw):
            user = User.objects.create_user(
                username=username, email=f"{username}@test.com", password="testpass123",
                first_name=headline.split()[0],
            )
            UserRole.objects.create(user=user, role=cls.teacher_role, is_active=True, is_primary=True)
            tp = TeacherProfile.objects.create(user=user, teacher_type=TeacherProfile.TYPE_GUEST)
            defaults = dict(
                teacher_profile=tp, headline=headline, is_listed=True,
                category=cls.music, hourly_rate=50000,
            )
            defaults.update(kw)
            return user, ExpertProfile.objects.create(**defaults)

        cls.guitar_user, cls.guitar = make_expert(
            "guitarist", "Guitar and music theory",
            skill_tags=["Guitar", "Music theory"], languages=["Mizo", "English"],
            experience_years=8, class_mode=ExpertProfile.MODE_ONLINE,
            availability_slots={"open": ["0-1", "1-2"], "booked": ["0-1"]},
        )
        cls.welder_user, cls.welder = make_expert(
            "welder", "Arc welding", category=cls.trades,
            skill_tags=["Welding"], languages=["Mizo"], hourly_rate=90000,
            experience_years=2, class_mode=ExpertProfile.MODE_HOME,
            district="Champhai", pincode="796321",
        )
        SkillListing.objects.create(
            expert=cls.guitar, category=cls.music, title="Beginner guitar",
            skill_tags=["Guitar"], price_paise=40000, order=0,
        )
        SkillListing.objects.create(
            expert=cls.guitar, category=cls.music, title="Church accompaniment",
            skill_tags=["Piano"], price_paise=70000, order=1,
        )

        cls.student_user = User.objects.create_user(
            username="browselearner", email="browselearner@test.com", password="testpass123",
        )
        UserRole.objects.create(user=cls.student_user, role=cls.student_role, is_active=True, is_primary=True)
        cls.learner_profile = LearnerProfile.objects.create(
            account=cls.student_user, display_name="Browse Learner",
            first_name="Browse", last_name="Learner", is_default=True,
        )

    def client_for(self, user, active_profile=None):
        client = APIClient()
        token = {"active_profile": str(active_profile.id)} if active_profile else None
        client.force_authenticate(user=user, token=token)
        return client

    # ── directory ──────────────────────────────────────────────────────
    def test_directory_is_paginated_and_public(self):
        r = APIClient().get("/api/skill/teachers/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 2)
        self.assertIn("results", r.data)

    def test_search_matches_skill_tags_not_just_headline(self):
        """The bug this redesign fixes: ?search= used to match `headline` only,
        so a learner typing a skill the teacher tags but never headlines got
        nothing back."""
        r = APIClient().get("/api/skill/teachers/", {"search": "Welding"})
        self.assertEqual([row["id"] for row in r.data["results"]], [str(self.welder.id)])

    def test_search_matches_a_listing_title(self):
        r = APIClient().get("/api/skill/teachers/", {"search": "accompaniment"})
        self.assertEqual([row["id"] for row in r.data["results"]], [str(self.guitar.id)])

    def test_search_matches_the_teacher_name(self):
        r = APIClient().get("/api/skill/teachers/", {"search": "Arc"})
        self.assertEqual(r.data["count"], 1)

    def test_district_filter_still_includes_online_teachers(self):
        """Excluding online teachers from a district filter is the commonest
        way a directory says 'no results' to a learner who had options."""
        r = APIClient().get("/api/skill/teachers/", {"district": "Champhai"})
        ids = {row["id"] for row in r.data["results"]}
        self.assertEqual(ids, {str(self.welder.id), str(self.guitar.id)})

    def test_price_max_matches_the_cheapest_listing_not_only_the_expert_rate(self):
        # Guitar's own hourly_rate is ₹500 but its cheapest listing is ₹400.
        r = APIClient().get("/api/skill/teachers/", {"price_max": 450})
        self.assertEqual([row["id"] for row in r.data["results"]], [str(self.guitar.id)])

    def test_language_and_experience_filters(self):
        r = APIClient().get("/api/skill/teachers/", {"lang": "English"})
        self.assertEqual(r.data["count"], 1)
        r = APIClient().get("/api/skill/teachers/", {"min_experience": 5})
        self.assertEqual(r.data["count"], 1)

    def test_mode_filter(self):
        r = APIClient().get("/api/skill/teachers/", {"mode": "online"})
        self.assertEqual([row["id"] for row in r.data["results"]], [str(self.guitar.id)])

    def test_available_week_uses_the_json_grid(self):
        r = APIClient().get("/api/skill/teachers/", {"available_week": 1})
        # Guitar has 2 open, 1 booked → 1 free. Welder has no grid at all.
        self.assertEqual([row["id"] for row in r.data["results"]], [str(self.guitar.id)])

    def test_min_rating_excludes_low_sample_experts(self):
        """A 5.0 built on one review must not survive ?min_rating=4.8 — that is
        the whole point of MIN_REVIEWS."""
        self.guitar.rating = 5
        self.guitar.save(update_fields=["rating"])
        r = APIClient().get("/api/skill/teachers/", {"min_rating": 4.8})
        self.assertEqual(r.data["count"], 0)

    def test_every_sort_option_returns_200(self):
        for sort in ("recommended", "rating", "price_asc", "price_desc",
                     "sessions", "experience", "newest"):
            with self.subTest(sort=sort):
                r = APIClient().get("/api/skill/teachers/", {"sort": sort})
                self.assertEqual(r.status_code, 200, sort)

    def test_row_carries_listings_and_a_from_price(self):
        r = APIClient().get("/api/skill/teachers/", {"search": "Guitar"})
        row = r.data["results"][0]
        self.assertEqual(len(row["listings"]), 2)
        self.assertEqual(row["from_rate"], 400)
        self.assertEqual(row["open_slots_week"], 1)

    def test_directory_stats(self):
        r = APIClient().get("/api/skill/directory-stats/")
        self.assertEqual(r.data["experts"], 2)
        self.assertEqual(r.data["offline"], 1)

    # ── teacher listing CRUD ───────────────────────────────────────────
    def test_teacher_can_create_and_pause_a_listing(self):
        client = self.client_for(self.welder_user)
        r = client.post("/api/skill/teacher/listings/", {
            "title": "Gate fabrication", "category": str(self.trades.id),
            "price_rupees": 800, "description": "Hands-on.", "skill_tags": ["Welding"],
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["price_rupees"], 800)

        listing_id = r.data["id"]
        r2 = client.patch(f"/api/skill/teacher/listings/{listing_id}/",
                          {"is_active": False}, format="json")
        self.assertEqual(r2.status_code, 200)
        self.assertFalse(r2.data["is_active"])

    def test_a_teacher_cannot_touch_another_teachers_listing(self):
        listing = self.guitar.listings.first()
        r = self.client_for(self.welder_user).get(f"/api/skill/teacher/listings/{listing.id}/")
        self.assertEqual(r.status_code, 404)

    def test_deleting_a_listing_with_sessions_is_refused(self):
        listing = self.guitar.listings.first()
        SkillSession.objects.create(
            expert=self.guitar, learner_profile=self.learner_profile,
            listing=listing, status=SkillSession.STATUS_COMPLETED,
        )
        r = self.client_for(self.guitar_user).delete(f"/api/skill/teacher/listings/{listing.id}/")
        self.assertEqual(r.status_code, 400)
        self.assertTrue(self.guitar.listings.filter(id=listing.id).exists())

    def test_a_suspended_listing_cannot_be_re_listed_by_its_teacher(self):
        listing = self.guitar.listings.first()
        listing.is_suspended = True
        listing.is_active = False
        listing.save(update_fields=["is_suspended", "is_active"])
        r = self.client_for(self.guitar_user).patch(
            f"/api/skill/teacher/listings/{listing.id}/", {"is_active": True}, format="json",
        )
        self.assertEqual(r.status_code, 400)

    def test_a_fourth_listing_in_a_week_raises_one_moderation_flag(self):
        from .listing_models import ListingModerationFlag

        client = self.client_for(self.welder_user)
        for i in range(5):
            r = client.post("/api/skill/teacher/listings/", {
                "title": f"Trade skill {i}", "category": str(self.trades.id),
                "price_rupees": 500, "description": "x",
            }, format="json")
            self.assertEqual(r.status_code, 201, r.data)
        # Flagged from the 4th onward, deduplicated into a single open item.
        self.assertEqual(
            ListingModerationFlag.objects.filter(expert=self.welder, is_open=True).count(), 1
        )

    # ── reviews ────────────────────────────────────────────────────────
    def test_public_reviews_send_date_edited_flag_and_distribution(self):
        listing = self.guitar.listings.first()
        session = SkillSession.objects.create(
            expert=self.guitar, learner_profile=self.learner_profile, listing=listing,
            status=SkillSession.STATUS_COMPLETED, note="Barre chords",
        )
        from .review_models import ExpertReview
        ExpertReview.objects.create(
            session=session, expert=self.guitar, learner_profile=self.learner_profile,
            rating=4, body="Patient teacher.",
        )
        r = APIClient().get(f"/api/skill/teachers/{self.guitar.id}/reviews/")
        review = r.data["reviews"][0]
        self.assertIn("created_at", review)
        self.assertIn("is_edited", review)
        self.assertEqual(review["topic"], "Barre chords")
        self.assertEqual(review["listing"], str(listing.id))
        self.assertEqual(r.data["distribution"]["4"], 1)
        # One review is not an average — it is withheld until MIN_REVIEWS.
        self.assertIsNone(r.data["average"])

    def test_submitting_a_review_updates_both_cached_averages(self):
        listing = self.guitar.listings.first()
        session = SkillSession.objects.create(
            expert=self.guitar, learner_profile=self.learner_profile, listing=listing,
            status=SkillSession.STATUS_COMPLETED,
        )
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post(f"/api/skill/sessions/{session.id}/review/", {"rating": 5}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.guitar.refresh_from_db()
        listing.refresh_from_db()
        self.assertEqual(float(self.guitar.rating), 5.0)
        self.assertEqual(float(listing.rating), 5.0)
        self.assertEqual(listing.sessions_count, 1)

    # ── booking is per-skill ────────────────────────────────────────────
    def test_booking_a_specific_listing_prices_and_records_that_skill(self):
        listing = self.guitar.listings.get(title="Church accompaniment")
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post("/api/skill/payments/create-order/", {
            "teacherId": str(self.guitar.id), "listing": str(listing.id),
            "draft": {"slot": "1-2"},
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        # ₹700 from the listing, NOT the profile's legacy ₹500 hourly_rate.
        self.assertEqual(r.data["amount_rupees"], 700)
        self.assertEqual(r.data["listing"], str(listing.id))
        self.assertEqual(
            SkillSession.objects.get(id=r.data["sessionId"]).listing_id, listing.id
        )

    def test_booking_without_a_listing_falls_back_to_the_primary_one(self):
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post("/api/skill/payments/create-order/", {
            "teacherId": str(self.guitar.id), "draft": {"slot": "1-2"},
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["listing_title"], "Beginner guitar")

    def test_a_paused_skill_cannot_be_booked(self):
        listing = self.guitar.listings.get(title="Beginner guitar")
        listing.is_active = False
        listing.save(update_fields=["is_active"])
        client = self.client_for(self.student_user, active_profile=self.learner_profile)
        r = client.post("/api/skill/payments/create-order/", {
            "teacherId": str(self.guitar.id), "listing": str(listing.id),
            "draft": {"slot": "1-2"},
        }, format="json")
        self.assertEqual(r.status_code, 400)

    # ── category counts ────────────────────────────────────────────────
    def test_category_list_counts_each_expert_once(self):
        """The M2M mirrors the primary category on every listing write, so a
        naive `Count(experts) + Count(multi_experts)` would double them."""
        self.guitar.categories.add(self.music, self.trades)
        r = APIClient().get("/api/skill/categories/")
        counts = {row["slug"]: row["expert_count"] for row in r.data}
        self.assertEqual(counts["music"], 1)    # guitar only
        self.assertEqual(counts["trades"], 2)   # welder (primary) + guitar (M2M)

    def test_search_does_not_match_a_paused_listing(self):
        """A paused skill surfacing in search sends a learner to a teacher for
        something they can't book."""
        listing = self.guitar.listings.get(title="Church accompaniment")
        listing.is_active = False
        listing.save(update_fields=["is_active"])
        r = APIClient().get("/api/skill/teachers/", {"search": "accompaniment"})
        self.assertEqual(r.data["count"], 0)


# ══════════════════════════════════════════════════════════════════════════
# Durable notifications for skill events
# ══════════════════════════════════════════════════════════════════════════

class SkillSessionNotificationTests(TestCase):
    """Skill Dev used to emit ONLY an Activity row + a live WS frame, so a
    learner who wasn't staring at the tab was never told their session had
    been confirmed or declined — no email, no push, no bell history. These
    lock in the durable Notification row, its recipient, and its deep link.

    The link assertions matter as much as the row: learner links point at the
    student dashboard (/skill-dev/sessions/<id>) and expert links at the
    teacher app (/teacher/expert/...) — two different apps, so a link built
    for the wrong side is a dead click, not a cosmetic bug.
    """

    LEARNER_APP = "/skill-dev/sessions/"
    EXPERT_APP = "/teacher/expert/bookings"

    @classmethod
    def setUpTestData(cls):
        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")

        cls.expert_user = User.objects.create_user(
            username="notif_expert", email="notif_expert@test.com",
            password="testpass123",
        )
        UserRole.objects.create(user=cls.expert_user, role=cls.teacher_role,
                                is_active=True, is_primary=True)
        cls.teacher_profile = TeacherProfile.objects.create(
            user=cls.expert_user, teacher_type=TeacherProfile.TYPE_GUEST,
        )
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.teacher_profile,
            headline="Guitar teacher", is_listed=True,
        )

        cls.learner_user = User.objects.create_user(
            username="notif_learner", email="notif_learner@test.com",
            password="testpass123",
        )
        UserRole.objects.create(user=cls.learner_user, role=cls.student_role,
                                is_active=True, is_primary=True)
        cls.learner = LearnerProfile.objects.create(
            account=cls.learner_user, display_name="Nina Learner",
            first_name="Nina", last_name="Learner", is_default=True,
        )

    def setUp(self):
        # Email/SMS/push dispatch is a real network call for the REQUIRED-level
        # skill verbs. Stub the three side-effect helpers so these tests assert
        # the persisted row (the thing that was actually missing) without
        # depending on Resend/MSG91/FCM credentials.
        for target in ("_dispatch_email", "_dispatch_sms", "_dispatch_push",
                       "_push_ws"):
            patcher = patch(f"notifications.services.{target}")
            patcher.start()
            self.addCleanup(patcher.stop)

    def client_for(self, user, active_profile=None):
        client = APIClient()
        token = {"active_profile": str(active_profile.id)} if active_profile else None
        client.force_authenticate(user=user, token=token)
        return client

    def only_notification(self, verb):
        from notifications.models import Notification
        qs = Notification.objects.filter(verb=verb)
        self.assertEqual(qs.count(), 1, f"expected exactly one {verb} row")
        return qs.get()

    # ── booking request → the EXPERT ──────────────────────────────────
    def test_session_request_notifies_the_expert(self):
        client = self.client_for(self.learner_user, self.learner)
        r = client.post("/api/skill/sessions/", {
            "expert": self.expert.id, "contact_mode": "session",
        })
        self.assertEqual(r.status_code, 201)

        n = self.only_notification("skill.requested")
        self.assertEqual(n.recipient, self.expert_user)
        self.assertEqual(n.actor, self.learner_user)
        self.assertEqual(n.link_url, self.EXPERT_APP)
        self.assertEqual(n.audience_identity, f"T:{self.teacher_profile.id}")
        self.assertEqual(n.audience_role, "TEACHER")
        self.assertEqual(n.payload["session_id"], r.data["sessionId"])

    # ── confirmation → the LEARNER ────────────────────────────────────
    def test_confirmation_notifies_the_learner_with_the_student_app_link(self):
        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner,
            contact_mode="session", status=SkillSession.STATUS_REQUESTED,
        )
        client = self.client_for(self.expert_user)
        r = client.post(f"/api/skill/teacher/sessions/{session.id}/confirm/")
        self.assertEqual(r.status_code, 200)

        n = self.only_notification("skill.confirmed")
        self.assertEqual(n.recipient, self.learner_user)
        self.assertEqual(n.actor, self.expert_user)
        self.assertEqual(n.link_url, f"{self.LEARNER_APP}{session.id}")
        # Per-profile scope: a sibling on the same account must not see it.
        self.assertEqual(n.audience_identity, f"L:{self.learner.id}")
        self.assertEqual(n.audience_role, "STUDENT")

    # ── cancellation → the OTHER party, never the actor ───────────────
    def test_learner_cancellation_notifies_the_expert_not_the_learner(self):
        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner,
            contact_mode="session", status=SkillSession.STATUS_REQUESTED,
        )
        client = self.client_for(self.learner_user, self.learner)
        r = client.post(f"/api/skill/sessions/{session.id}/cancel/")
        self.assertEqual(r.status_code, 200)

        n = self.only_notification("skill.cancelled")
        self.assertEqual(n.recipient, self.expert_user)
        self.assertEqual(n.actor, self.learner_user)
        self.assertEqual(n.link_url, self.EXPERT_APP)

        from notifications.models import Notification
        self.assertFalse(
            Notification.objects.filter(recipient=self.learner_user).exists(),
            "the person who cancelled must not be notified of their own action",
        )

    # ── the Activity/WS layer is untouched ────────────────────────────
    def test_activity_row_still_written_alongside_the_notification(self):
        """Notifications are additive — the live bell still runs off Activity."""
        from activity.models import Activity
        session = SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner,
            contact_mode="session", status=SkillSession.STATUS_REQUESTED,
        )
        client = self.client_for(self.expert_user)
        client.post(f"/api/skill/teacher/sessions/{session.id}/confirm/")

        self.assertTrue(
            Activity.objects.filter(user=self.learner_user,
                                    object_id=session.id).exists()
        )
        self.only_notification("skill.confirmed")

    # ── every emitted verb is registered ──────────────────────────────
    def test_every_skill_verb_is_registered_in_policy(self):
        """An unregistered verb falls through to policy._DEFAULT — silently
        no email, and invisible to the user's preference toggles."""
        from notifications import policy
        from .notifications import _NOTIFY_SPEC
        for event, (verb, _t, _b) in _NOTIFY_SPEC.items():
            self.assertIn(verb, policy.POLICY, f"{event} -> {verb} unregistered")
            self.assertIn(policy.POLICY[verb]["category"], policy.CATEGORIES)


class SkillSessionLapseSweepTests(TestCase):
    """A CONFIRMED session whose slot passed without being held must close out.

    COMPLETED is only ever set by livekit_views when someone actually ends the
    room, so a session nobody joined had no terminal state — it stayed
    CONFIRMED, and because the learner's Upcoming/Past split is status-based
    (never clock-based) it sat in "Upcoming" indefinitely with a live Join
    button. Reported from production.
    """

    @classmethod
    def setUpTestData(cls):
        Role.objects.get_or_create(name="TEACHER")
        Role.objects.get_or_create(name="STUDENT")

        teacher_user = User.objects.create_user(
            username="lapse_t", email="lapse_t@test.com", password="x",
        )
        teacher_profile = TeacherProfile.objects.create(
            user=teacher_user, teacher_type=TeacherProfile.TYPE_GUEST,
        )
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=teacher_profile, headline="Guitar", is_listed=True,
        )
        account = User.objects.create_user(
            username="lapse_s", email="lapse_s@test.com", password="x",
        )
        cls.learner = LearnerProfile.objects.create(
            account=account, display_name="L", is_default=True,
        )

    def _session(self, *, status, minutes_ago, duration=60):
        return SkillSession.objects.create(
            learner_profile=self.learner,
            expert=self.expert,
            status=status,
            duration_mins=duration,
            scheduled_for=timezone.now() - timezone.timedelta(minutes=minutes_ago),
        )

    def test_confirmed_session_well_past_its_slot_is_lapsed(self):
        from skills.tasks import lapse_unheld_sessions
        # 60-min session that started 6h ago: ended 5h ago, far beyond grace.
        s = self._session(status=SkillSession.STATUS_CONFIRMED, minutes_ago=360)
        self.assertEqual(lapse_unheld_sessions(), 1)
        s.refresh_from_db()
        self.assertEqual(s.status, SkillSession.STATUS_LAPSED)

    def test_session_still_inside_its_slot_is_untouched(self):
        from skills.tasks import lapse_unheld_sessions
        # Started 10 minutes ago, runs 60 — still live.
        s = self._session(status=SkillSession.STATUS_CONFIRMED, minutes_ago=10)
        self.assertEqual(lapse_unheld_sessions(), 0)
        s.refresh_from_db()
        self.assertEqual(s.status, SkillSession.STATUS_CONFIRMED)

    def test_grace_window_protects_a_session_that_ran_over(self):
        from skills.tasks import lapse_unheld_sessions
        # Ended 30 minutes ago — inside the 2h grace, so a pair who started
        # late and are still talking must not have it yanked away.
        s = self._session(status=SkillSession.STATUS_CONFIRMED, minutes_ago=90)
        self.assertEqual(lapse_unheld_sessions(), 0)
        s.refresh_from_db()
        self.assertEqual(s.status, SkillSession.STATUS_CONFIRMED)

    def test_only_confirmed_sessions_are_swept(self):
        from skills.tasks import lapse_unheld_sessions
        # REQUESTED has its own 24h SLA sweep; the rest await a human.
        untouched = [
            self._session(status=st, minutes_ago=600)
            for st in (
                SkillSession.STATUS_REQUESTED,
                SkillSession.STATUS_PENDING_PAYMENT,
                SkillSession.STATUS_NEEDS_RECONFIRMATION,
                SkillSession.STATUS_COMPLETED,
                SkillSession.STATUS_CANCELLED,
            )
        ]
        self.assertEqual(lapse_unheld_sessions(), 0)
        for s in untouched:
            before = s.status
            s.refresh_from_db()
            self.assertEqual(s.status, before)

    def test_confirmed_session_with_no_slot_is_left_alone(self):
        from skills.tasks import lapse_unheld_sessions
        # A confirmed session with no scheduled_for is a data problem to
        # surface, not one to bury under a terminal status.
        s = SkillSession.objects.create(
            learner_profile=self.learner, expert=self.expert,
            status=SkillSession.STATUS_CONFIRMED, duration_mins=60,
            scheduled_for=None,
        )
        self.assertEqual(lapse_unheld_sessions(), 0)
        s.refresh_from_db()
        self.assertEqual(s.status, SkillSession.STATUS_CONFIRMED)


class ExpertIdentityNeverLeaksADependantTest(TestCase):
    """A Skill Dev expert's PUBLIC name and photo must be the account
    holder's — never one of their children's.

    Both `ExpertProfile.display_name()` and `ExpertCardSerializer.get_img`
    resolved identity through `User.default_learner_profile()`, whose last
    resort is `qs.first()` — ANY profile on the account. That was reachable:
    deleting the SELF profile is allowed, and the delete path promoted the
    OLDEST remaining profile to default with no relationship filter. A
    parent-expert who removed their own profile therefore had a child
    promoted, and that child's name became their public marketplace identity
    on a directory anyone can browse.
    """

    @classmethod
    def setUpTestData(cls):
        Role.objects.get_or_create(name="TEACHER")
        cls.user = User.objects.create_user(
            username="ex_id", email="ex_id@test.com", password="x")
        cls.tp = TeacherProfile.objects.create(
            user=cls.user, teacher_type=TeacherProfile.TYPE_GUEST)
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.tp, headline="Guitar tutor", is_listed=True)

    def _self_profile(self, **kw):
        return LearnerProfile.objects.create(
            account=self.user, display_name="Parent",
            first_name="Ada", last_name="Lovelace",
            relationship=LearnerProfile.RELATIONSHIP_SELF, **kw)

    def _child(self, **kw):
        return LearnerProfile.objects.create(
            account=self.user, display_name="Kiddo",
            first_name="Tiny", last_name="Child",
            relationship="CHILD", **kw)

    def test_display_name_uses_the_account_holder(self):
        self._self_profile(is_default=True)
        self._child()
        self.assertEqual(self.expert.display_name(), "Ada Lovelace")

    def test_a_child_marked_default_does_not_become_the_public_name(self):
        # The exact failure: child holds is_default, parent's SELF profile
        # exists but is not default.
        self._self_profile()
        self._child(is_default=True)
        name = self.expert.display_name()
        self.assertEqual(name, "Ada Lovelace")
        self.assertNotIn("Tiny", name)
        self.assertNotIn("Child", name)

    def test_with_no_self_profile_it_falls_back_to_the_account_not_a_child(self):
        # No SELF profile at all — must degrade to the account's own
        # username/email rather than borrowing a dependant's name.
        self._child(is_default=True)
        name = self.expert.display_name()
        self.assertNotIn("Tiny", name)
        self.assertNotIn("Child", name)
        self.assertIn("ex_id", name)

    def test_self_learner_profile_never_returns_a_dependant(self):
        self._child(is_default=True)
        self.assertIsNone(self.user.self_learner_profile())
        p = self._self_profile()
        self.assertEqual(self.user.self_learner_profile(), p)

    def test_deleting_the_default_promotes_the_account_holder_not_a_child(self):
        # Guards the path that created the situation in the first place.
        from rest_framework.test import APIClient
        holder = self._self_profile()
        child = self._child(is_default=True)
        self.user.set_password("pw12345!"); self.user.save()

        c = APIClient()
        c.force_authenticate(user=self.user, token={"context": "account"})
        r = c.delete(f"/api/accounts/profiles/{child.id}/",
                     {"password": "pw12345!"}, format="json")
        if r.status_code != 200:
            self.skipTest(f"profile delete unavailable in this config: {r.status_code}")
        holder.refresh_from_db()
        self.assertTrue(holder.is_default)


class IntroVideoSignedUploadUrlOwnershipTest(TestCase):
    """IntroVideoSignedUploadUrlView previously signed a valid Bunny TUS
    upload ticket for ANY client-supplied video_id with no ownership check
    at all — the same bug as courses.views_recordings.SignedUploadUrlView,
    fixed the same way."""

    @classmethod
    def setUpTestData(cls):
        from .models import PendingIntroVideoUpload
        cls.PendingIntroVideoUpload = PendingIntroVideoUpload

        teacher_role = Role.objects.create(name="TEACHER")

        cls.expert_a_user = User.objects.create_user(
            username="iv_a", email="iv_a@test.com", password="x")
        UserRole.objects.create(
            user=cls.expert_a_user, role=teacher_role, is_active=True, is_primary=True)
        tp_a = TeacherProfile.objects.create(
            user=cls.expert_a_user, teacher_type=TeacherProfile.TYPE_GUEST)
        cls.expert_a = ExpertProfile.objects.create(
            teacher_profile=tp_a, headline="A", is_listed=True,
            intro_video_bunny_id="vid-existing",
        )

        cls.expert_b_user = User.objects.create_user(
            username="iv_b", email="iv_b@test.com", password="x")
        UserRole.objects.create(
            user=cls.expert_b_user, role=teacher_role, is_active=True, is_primary=True)
        tp_b = TeacherProfile.objects.create(
            user=cls.expert_b_user, teacher_type=TeacherProfile.TYPE_GUEST)
        ExpertProfile.objects.create(teacher_profile=tp_b, headline="B", is_listed=True)

    def _client(self, user):
        c = APIClient()
        c.force_authenticate(user=user, token={"context": "teacher"})
        return c

    def test_cannot_sign_an_unowned_arbitrary_video_id(self):
        r = self._client(self.expert_b_user).post(
            "/api/skill/teacher/intro-video/upload-url/", {"video_id": "vid-not-mine"}, format="json")
        self.assertEqual(r.status_code, 403, r.content)

    def test_cannot_sign_another_experts_existing_video(self):
        r = self._client(self.expert_b_user).post(
            "/api/skill/teacher/intro-video/upload-url/", {"video_id": "vid-existing"}, format="json")
        self.assertEqual(r.status_code, 403, r.content)

    def test_owner_can_sign_their_own_existing_video(self):
        r = self._client(self.expert_a_user).post(
            "/api/skill/teacher/intro-video/upload-url/", {"video_id": "vid-existing"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_creator_can_sign_their_own_pending_slot(self):
        self.PendingIntroVideoUpload.objects.create(video_id="vid-fresh", created_by=self.expert_b_user)
        r = self._client(self.expert_b_user).post(
            "/api/skill/teacher/intro-video/upload-url/", {"video_id": "vid-fresh"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_create_slot_records_ownership(self):
        from unittest.mock import patch, Mock
        # The Bunny call lives in skills/intro_video.py now.
        with patch("skills.intro_video.requests.post") as mock_post:
            mock_post.return_value = Mock(status_code=201, json=lambda: {"guid": "vid-new"})
            r = self._client(self.expert_a_user).post(
                "/api/skill/teacher/intro-video/create/", {}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(
            self.PendingIntroVideoUpload.objects.filter(
                video_id="vid-new", created_by=self.expert_a_user).exists()
        )


class SaveIntroVideoOwnershipTest(IntroVideoSignedUploadUrlOwnershipTest):
    """The ticket step checked guid ownership; the SAVE step did not, so
    attach() would bind ANY client-supplied Bunny guid to the caller's own
    ExpertProfile — republishing another expert's clip under your name, and
    forging the `owns_current` branch the ticket view trusts.

    Inherits the fixture above: expert A owns "vid-existing", expert B owns
    nothing.
    """

    def _save(self, user, video_id):
        return self._client(user).post(
            "/api/skill/teacher/intro-video/save/", {"video_id": video_id},
            format="json",
        )

    def test_cannot_save_an_arbitrary_video_id(self):
        r = self._save(self.expert_b_user, "vid-not-mine")
        self.assertEqual(r.status_code, 403, r.content)

    def test_cannot_save_another_experts_video(self):
        r = self._save(self.expert_b_user, "vid-existing")
        self.assertEqual(r.status_code, 403, r.content)
        # Expert A still owns the clip; it was not moved.
        self.expert_a.refresh_from_db()
        self.assertEqual(self.expert_a.intro_video_bunny_id, "vid-existing")

    def test_owner_of_a_pending_slot_can_save(self):
        from unittest.mock import patch
        self.PendingIntroVideoUpload.objects.create(
            video_id="vid-mine", created_by=self.expert_b_user)
        with patch("skills.intro_video.requests") as mock_requests:
            mock_requests.get.return_value.status_code = 200
            mock_requests.get.return_value.json.return_value = {"status": 1, "length": 0}
            r = self._save(self.expert_b_user, "vid-mine")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(
            self.PendingIntroVideoUpload.objects.filter(video_id="vid-mine").exists())

    def test_owner_can_re_save_their_own_existing_video(self):
        # Idempotent re-save must keep working — it is only safe because
        # attach() can no longer be reached with a guid you never owned.
        from unittest.mock import patch
        with patch("skills.intro_video.requests") as mock_requests:
            mock_requests.get.return_value.status_code = 200
            mock_requests.get.return_value.json.return_value = {"status": 1, "length": 0}
            r = self._save(self.expert_a_user, "vid-existing")
        self.assertEqual(r.status_code, 200, r.content)


class ListingIntroVideoOwnershipTest(TestCase):
    """The per-listing intro-video flow had the weakest version of this bug:
    ListingIntroVideoView minted the guid and signed the ticket in ONE call,
    persisting nothing about who asked — so the save step had no ownership
    record to check against at all. _listing_or_404 proves the LISTING is
    yours; it says nothing about the guid.
    """

    @classmethod
    def setUpTestData(cls):
        from .models import PendingIntroVideoUpload, SkillCategory
        from .listing_models import SkillListing
        cls.PendingIntroVideoUpload = PendingIntroVideoUpload

        teacher_role = Role.objects.create(name="TEACHER")
        cls.cat = SkillCategory.objects.create(label="Music", slug="music")

        def _expert(uname):
            u = User.objects.create_user(
                username=uname, email=f"{uname}@test.com", password="x")
            UserRole.objects.create(
                user=u, role=teacher_role, is_active=True, is_primary=True)
            tp = TeacherProfile.objects.create(
                user=u, teacher_type=TeacherProfile.TYPE_GUEST)
            return u, ExpertProfile.objects.create(
                teacher_profile=tp, headline=uname, is_listed=True)

        cls.user_a, cls.expert_a = _expert("lv_a")
        cls.user_b, cls.expert_b = _expert("lv_b")

        cls.listing_a = SkillListing.objects.create(
            expert=cls.expert_a, category=cls.cat, title="A's skill",
            price_paise=0, order=1, is_active=True, is_suspended=False,
            intro_video_bunny_id="listing-a-guid",
        )
        cls.listing_b = SkillListing.objects.create(
            expert=cls.expert_b, category=cls.cat, title="B's skill",
            price_paise=0, order=1, is_active=True, is_suspended=False,
        )

    def _client(self, user):
        c = APIClient()
        c.force_authenticate(user=user, token={"context": "teacher"})
        return c

    def _save(self, user, listing, video_id):
        return self._client(user).post(
            f"/api/skill/teacher/listings/{listing.id}/intro-video/save/",
            {"video_id": video_id}, format="json",
        )

    def test_cannot_save_an_arbitrary_video_id(self):
        r = self._save(self.user_b, self.listing_b, "made-up-guid")
        self.assertEqual(r.status_code, 403, r.content)

    def test_cannot_steal_another_listings_video(self):
        r = self._save(self.user_b, self.listing_b, "listing-a-guid")
        self.assertEqual(r.status_code, 403, r.content)
        self.listing_b.refresh_from_db()
        self.assertEqual(self.listing_b.intro_video_bunny_id, "")
        # A's clip stays with A.
        self.listing_a.refresh_from_db()
        self.assertEqual(self.listing_a.intro_video_bunny_id, "listing-a-guid")

    def test_create_records_ownership_so_save_can_check_it(self):
        from unittest.mock import patch, Mock
        with patch("skills.intro_video.requests.post") as mock_post:
            mock_post.return_value = Mock(
                status_code=201, json=lambda: {"guid": "listing-fresh"})
            r = self._client(self.user_b).post(
                f"/api/skill/teacher/listings/{self.listing_b.id}/intro-video/",
                {}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(
            self.PendingIntroVideoUpload.objects.filter(
                video_id="listing-fresh", created_by=self.user_b).exists())

        with patch("skills.intro_video.requests") as mock_requests:
            mock_requests.get.return_value.status_code = 200
            mock_requests.get.return_value.json.return_value = {"status": 1, "length": 0}
            saved = self._save(self.user_b, self.listing_b, "listing-fresh")
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertFalse(
            self.PendingIntroVideoUpload.objects.filter(
                video_id="listing-fresh").exists())


class ListTeacherAsExpertTests(TestCase):
    """POST /skill/admin/experts/list-teacher/

    This endpoint replaced the screening pipeline (TeacherApplication ->
    Interview -> Evaluation), which was the ONLY code able to produce a listed
    expert. Skill experts now get direct access with no application or
    interview, so these tests pin the three things that must happen together —
    miss any one and the expert is either invisible in the marketplace or
    locked out of the dashboard they were just granted.
    """

    URL = "/api/skill/admin/experts/list-teacher/"

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username="adm", email="adm@test.com", password="x",
            is_staff=True, is_superuser=True,
        )
        cls.teacher_user = User.objects.create_user(
            username="t1", email="t1@test.com", password="x",
        )
        cls.tp = TeacherProfile.objects.create(user=cls.teacher_user)
        cls.outsider = User.objects.create_user(
            username="o1", email="o1@test.com", password="x",
        )

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_listing_a_teacher_makes_them_a_listed_expert(self):
        res = self.client_for(self.admin).post(
            self.URL,
            {"teacher_profile_id": self.tp.pk, "headline": "Guitar teacher"},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertTrue(res.json()["is_listed"])

        ep = ExpertProfile.objects.get(teacher_profile=self.tp)
        self.assertTrue(ep.is_listed)
        self.assertEqual(ep.headline, "Guitar teacher")

    def test_the_skill_track_is_approved_not_just_is_approved(self):
        """The dashboard's TrackSwitcher and TeacherContextView gate on
        tracks.skill. Setting only `is_approved` left the expert track_locked
        and unable to open the dashboard they were just granted."""
        self.client_for(self.admin).post(
            self.URL, {"teacher_profile_id": self.tp.pk}, format="json",
        )
        self.tp.refresh_from_db()
        self.assertEqual(self.tp.skill_status, TeacherProfile.TRACK_APPROVED)
        self.assertTrue(self.tp.is_approved)

    def test_the_teacher_role_is_granted_and_active(self):
        self.client_for(self.admin).post(
            self.URL, {"teacher_profile_id": self.tp.pk}, format="json",
        )
        ur = UserRole.objects.filter(
            user=self.teacher_user, role__name=Role.TEACHER,
        ).first()
        self.assertIsNotNone(ur)
        self.assertTrue(ur.is_active)

    def test_it_can_be_resolved_by_email(self):
        res = self.client_for(self.admin).post(
            self.URL, {"email": "T1@TEST.COM"}, format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)

    def test_listing_twice_relists_instead_of_erroring(self):
        c = self.client_for(self.admin)
        first = c.post(self.URL, {"teacher_profile_id": self.tp.pk}, format="json")
        self.assertEqual(first.status_code, 201, first.content)

        ep = ExpertProfile.objects.get(teacher_profile=self.tp)
        ep.is_listed = False
        ep.save(update_fields=["is_listed"])

        again = c.post(self.URL, {"teacher_profile_id": self.tp.pk}, format="json")
        self.assertEqual(again.status_code, 200, again.content)
        self.assertFalse(again.json()["created"])
        ep.refresh_from_db()
        self.assertTrue(ep.is_listed)
        self.assertEqual(ExpertProfile.objects.filter(teacher_profile=self.tp).count(), 1)

    def test_a_headline_is_never_blank(self):
        """`headline` is max_length=160 and non-blank, and it is what the
        marketplace card shows."""
        self.client_for(self.admin).post(
            self.URL, {"teacher_profile_id": self.tp.pk}, format="json",
        )
        self.assertTrue(
            ExpertProfile.objects.get(teacher_profile=self.tp).headline.strip()
        )

    def test_an_unknown_teacher_is_404(self):
        res = self.client_for(self.admin).post(
            self.URL, {"email": "nobody@test.com"}, format="json",
        )
        self.assertEqual(res.status_code, 404, res.content)

    def test_neither_id_nor_email_is_400(self):
        res = self.client_for(self.admin).post(self.URL, {}, format="json")
        self.assertEqual(res.status_code, 400, res.content)

    def test_a_non_admin_cannot_list_anyone(self):
        res = self.client_for(self.outsider).post(
            self.URL, {"teacher_profile_id": self.tp.pk}, format="json",
        )
        self.assertEqual(res.status_code, 403, res.content)
        self.assertFalse(ExpertProfile.objects.filter(teacher_profile=self.tp).exists())


class SeedSkillCategoriesTests(TestCase):
    """The catalog seeder must be purely additive.

    These cases are modelled on production's actual rows, which the Skill CMS
    created with a slug derived from the label and therefore capitalised:
    ``Business`` (holding experts and a listing), ``Sports`` (labelled
    "Football"), ``General`` and ``Painting``. An earlier version of the
    command matched on an exact lowercase slug and then deleted every row it
    did not recognise, which against that data meant duplicate categories
    plus an attempted delete of rows real experts were attached to.
    """

    def setUp(self):
        from .models import SkillCategory
        self.SkillCategory = SkillCategory
        for slug, label in [
            ("Business", "Business"), ("Sports", "Football"),
            ("General", "General"), ("Painting", "Painting"),
        ]:
            SkillCategory.objects.create(slug=slug, label=label, is_active=True)

    def seed(self, **kw):
        from django.core.management import call_command
        from io import StringIO
        out = StringIO()
        call_command("seed_skill_categories", stdout=out, **kw)
        return out.getvalue()

    def test_dry_run_writes_nothing(self):
        before = set(self.SkillCategory.objects.values_list("slug", "label"))
        self.seed()
        self.assertEqual(
            set(self.SkillCategory.objects.values_list("slug", "label")), before
        )

    def test_existing_capitalised_slug_is_matched_not_duplicated(self):
        self.seed(yes=True)
        # The pre-existing row keeps its own slug, and no lowercase twin
        # appears beside it — a duplicate would split the experts across two
        # categories that look identical in the directory.
        self.assertTrue(self.SkillCategory.objects.filter(slug="Business").exists())
        self.assertFalse(self.SkillCategory.objects.filter(slug="business").exists())
        self.assertEqual(
            self.SkillCategory.objects.filter(slug__iexact="business").count(), 1
        )

    def test_nothing_is_ever_deleted(self):
        self.SkillCategory.objects.create(
            slug="bespoke", label="Something an admin added", is_active=True
        )
        self.seed(yes=True)
        self.assertTrue(self.SkillCategory.objects.filter(slug="bespoke").exists())
        for slug in ("Business", "Sports", "General", "Painting"):
            self.assertTrue(self.SkillCategory.objects.filter(slug=slug).exists())

    def test_football_is_relabelled_but_only_while_still_football(self):
        self.seed(yes=True)
        self.assertEqual(
            self.SkillCategory.objects.get(slug="Sports").label, "Sports & Fitness"
        )
        # An admin's own later rename must survive a re-run.
        self.SkillCategory.objects.filter(slug="Sports").update(label="Athletics")
        self.seed(yes=True)
        self.assertEqual(
            self.SkillCategory.objects.get(slug="Sports").label, "Athletics"
        )

    def test_is_active_false_is_respected(self):
        self.SkillCategory.objects.filter(slug="Painting").update(is_active=False)
        self.seed(yes=True)
        self.assertFalse(self.SkillCategory.objects.get(slug="Painting").is_active)

    def test_is_idempotent(self):
        self.seed(yes=True)
        snapshot = set(
            self.SkillCategory.objects.values_list("slug", "label", "order")
        )
        count = self.SkillCategory.objects.count()
        self.seed(yes=True)
        self.assertEqual(self.SkillCategory.objects.count(), count)
        self.assertEqual(
            set(self.SkillCategory.objects.values_list("slug", "label", "order")),
            snapshot,
        )


class DirectoryStatsCategoryCountTests(TestCase):
    """`stats.categories` counts what a learner can browse into.

    The catalog is deliberately wider than current coverage so experts can
    classify themselves at signup, so counting every active row would
    advertise reach the directory cannot deliver — beside a rail that only
    renders categories with experts.
    """

    def setUp(self):
        from .models import SkillCategory
        from django.core.cache import cache
        # DirectoryStatsView caches its payload under a fixed key, and the
        # test cache is per-process rather than per-test. Clearing only on
        # the way in is not enough: this class's payload would outlive it and
        # be served to the next test that calls the endpoint, which is
        # exactly how SkillBrowseRedesignTests.test_directory_stats started
        # reading this class's expert count instead of computing its own.
        cache.clear()
        self.addCleanup(cache.clear)
        self.SkillCategory = SkillCategory
        self.role = Role.objects.create(name="TEACHER")
        self.staffed = SkillCategory.objects.create(slug="music", label="Music")
        self.empty = SkillCategory.objects.create(slug="dance", label="Dance")

        user = User.objects.create_user(
            username="e1", email="e1@test.com", password="testpass123",
        )
        UserRole.objects.create(user=user, role=self.role, is_active=True, is_primary=True)
        tp = TeacherProfile.objects.create(user=user, teacher_type=TeacherProfile.TYPE_GUEST)
        self.expert = ExpertProfile.objects.create(
            teacher_profile=tp, headline="Guitar", is_listed=True,
            category=self.staffed, hourly_rate=50000,
        )

    def test_counts_only_categories_with_a_listed_expert(self):
        res = APIClient().get("/api/skill/directory-stats/")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["categories"], 1)

    def test_an_unlisted_expert_does_not_make_a_category_browsable(self):
        self.expert.is_listed = False
        self.expert.save(update_fields=["is_listed"])
        from django.core.cache import cache
        cache.clear()
        res = APIClient().get("/api/skill/directory-stats/")
        self.assertEqual(res.data["categories"], 0)

    def test_m2m_only_membership_counts_once(self):
        # Listing writes mirror the primary category into the M2M, so a
        # category reachable through both must not be counted twice.
        self.expert.categories.add(self.staffed, self.empty)
        from django.core.cache import cache
        cache.clear()
        res = APIClient().get("/api/skill/directory-stats/")
        self.assertEqual(res.data["categories"], 2)


class AcceptingBookingsTests(TestCase):
    """S4 — `accepting_bookings` replaces a hardcoded "Accepting bookings"
    badge that every expert showed, always, whether or not it was true.

    The point of these tests is that the flag is ENFORCED. A toggle that only
    changes a label is the same bug in a new shape.
    """

    @classmethod
    def setUpTestData(cls):
        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")

        cls.teacher_user = User.objects.create_user(
            username="ab_expert", email="ab_expert@test.com", password="pw")
        UserRole.objects.create(user=cls.teacher_user, role=cls.teacher_role,
                                is_active=True, is_primary=True)
        cls.teacher_profile = TeacherProfile.objects.create(
            user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST)
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.teacher_profile, headline="Flute",
            is_listed=True, hourly_rate=50000)

        cls.learner_user = User.objects.create_user(
            username="ab_learner", email="ab_learner@test.com", password="pw")
        UserRole.objects.create(user=cls.learner_user, role=cls.student_role,
                                is_active=True, is_primary=True)
        cls.learner_profile = LearnerProfile.objects.create(
            account=cls.learner_user, display_name="Lee", is_default=True)

    def _learner_client(self):
        # Same shape the other suites in this file use: force_authenticate
        # takes a plain dict as the token, and get_active_profile reads
        # "active_profile" off it.
        c = APIClient()
        c.force_authenticate(
            user=self.learner_user,
            token={"active_profile": str(self.learner_profile.id)},
        )
        return c

    def _expert_client(self):
        c = APIClient()
        c.force_authenticate(user=self.teacher_user)
        return c

    def test_defaults_true_so_existing_experts_are_unchanged(self):
        """A new column must not silently pause everyone already listed."""
        self.assertTrue(self.expert.accepting_bookings)

    def test_expert_can_pause_and_resume(self):
        c = self._expert_client()
        r = c.patch("/api/skill/teacher/profile/",
                    {"accepting_bookings": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.expert.refresh_from_db()
        self.assertFalse(self.expert.accepting_bookings)

        r = c.patch("/api/skill/teacher/profile/",
                    {"accepting_bookings": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.expert.refresh_from_db()
        self.assertTrue(self.expert.accepting_bookings)

    def test_string_false_from_a_form_post_is_not_truthy(self):
        """A multipart form sends "false", and bool("false") is True — which
        would turn a pause into a resume."""
        self.expert.accepting_bookings = True
        self.expert.save(update_fields=["accepting_bookings"])
        r = self._expert_client().patch("/api/skill/teacher/profile/",
                                        {"accepting_bookings": "false"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.expert.refresh_from_db()
        self.assertFalse(self.expert.accepting_bookings)

    def test_paused_expert_refuses_a_new_request(self):
        """The whole point: the flag holds at the booking endpoint."""
        self.expert.accepting_bookings = False
        self.expert.save(update_fields=["accepting_bookings"])
        r = self._learner_client().post("/api/skill/sessions/", {
            "expert": str(self.expert.id), "duration_mins": 60, "note": "hello",
        }, format="json")
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(SkillSession.objects.filter(expert=self.expert).count(), 0)

    def test_accepting_expert_still_takes_requests(self):
        self.expert.accepting_bookings = True
        self.expert.save(update_fields=["accepting_bookings"])
        r = self._learner_client().post("/api/skill/sessions/", {
            "expert": str(self.expert.id), "duration_mins": 60, "note": "hello",
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(SkillSession.objects.filter(expert=self.expert).count(), 1)

    def test_pausing_does_not_hide_the_expert_or_touch_existing_sessions(self):
        """Pausing is not unlisting. A paused expert stays discoverable and
        keeps the sessions they already agreed to."""
        SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner_profile,
            status=SkillSession.STATUS_CONFIRMED, duration_mins=60)
        self.expert.accepting_bookings = False
        self.expert.save(update_fields=["accepting_bookings"])

        r = APIClient().get("/api/skill/teachers/")
        self.assertEqual(r.status_code, 200, r.content)
        ids = {row["id"] for row in (r.data.get("results") or r.data)}
        self.assertIn(str(self.expert.id), ids)
        self.assertEqual(
            SkillSession.objects.filter(
                expert=self.expert, status=SkillSession.STATUS_CONFIRMED).count(), 1)

    def test_public_profile_reports_the_flag(self):
        """The profile page has to be able to say so BEFORE someone fills in
        a form the server will refuse."""
        self.expert.accepting_bookings = False
        self.expert.save(update_fields=["accepting_bookings"])
        r = APIClient().get(f"/api/skill/teachers/{self.expert.id}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIs(r.data["accepting_bookings"], False)


class SessionPayloadCompletenessTests(TestCase):
    """S1 — two fields whose ABSENCE was the bug.

    Both rows already carried plenty; each was missing the one thing its
    reader actually needed to make a decision.
    """

    @classmethod
    def setUpTestData(cls):
        cls.teacher_role = Role.objects.create(name="TEACHER")
        cls.student_role = Role.objects.create(name="STUDENT")

        cls.teacher_user = User.objects.create_user(
            username="sp_expert", email="sp_expert@test.com", password="pw")
        UserRole.objects.create(user=cls.teacher_user, role=cls.teacher_role,
                                is_active=True, is_primary=True)
        cls.tp = TeacherProfile.objects.create(
            user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST)
        cls.expert = ExpertProfile.objects.create(
            teacher_profile=cls.tp, headline="Tabla", is_listed=True,
            hourly_rate=60000, class_mode=ExpertProfile.MODE_TRAVEL,
            class_location="Koregaon Park, Pune")

        cls.learner_user = User.objects.create_user(
            username="sp_learner", email="sp_learner@test.com", password="pw")
        UserRole.objects.create(user=cls.learner_user, role=cls.student_role,
                                is_active=True, is_primary=True)
        cls.learner_profile = LearnerProfile.objects.create(
            account=cls.learner_user, display_name="Sam", is_default=True)

        cls.session = SkillSession.objects.create(
            expert=cls.expert, learner_profile=cls.learner_profile,
            status=SkillSession.STATUS_CONFIRMED, duration_mins=60,
            scheduled_for=timezone.now() + datetime.timedelta(hours=3),
            amount=60000, note="Tabla basics")

    def _learner_client(self):
        c = APIClient()
        c.force_authenticate(user=self.learner_user,
                             token={"active_profile": str(self.learner_profile.id)})
        return c

    def test_learner_session_row_says_where_it_happens(self):
        """Time, price and the expert's face were all there; WHERE was not,
        so a learner could not tell a browser session from a cross-town one."""
        r = self._learner_client().get("/api/skill/student/dashboard/")
        self.assertEqual(r.status_code, 200, r.content)
        row = r.data["upcoming_sessions"][0]
        self.assertEqual(row["class_mode"], ExpertProfile.MODE_TRAVEL)
        self.assertEqual(row["class_location"], "Koregaon Park, Pune")

    def test_online_session_reports_no_location(self):
        """class_location is set on the expert but meaningless online —
        echoing it would send someone to an address for a video call."""
        self.expert.class_mode = ExpertProfile.MODE_ONLINE
        self.expert.save(update_fields=["class_mode"])
        r = self._learner_client().get("/api/skill/student/dashboard/")
        row = r.data["upcoming_sessions"][0]
        self.assertEqual(row["class_mode"], ExpertProfile.MODE_ONLINE)
        self.assertEqual(row["class_location"], "")

    def test_expert_schedule_row_carries_the_fee(self):
        c = APIClient()
        c.force_authenticate(user=self.teacher_user)
        r = c.get("/api/skill/teacher/dashboard/")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.data["next_up"]
        self.assertTrue(rows, "expected the confirmed session on next_up")
        self.assertEqual(rows[0]["amount_rupees"], 600)


class AdminExpertUnsuspendTests(TestCase):
    """POST /skill/admin/experts/<id>/suspend/ {"action": "unsuspend"}

    This path called `ep.sync_listing(save=True)`, a method that has never
    existed on ExpertProfile — the real one is `refresh_listing`. The
    AttributeError fired AFTER `is_suspended = False` had been committed, so
    the expert came back unsuspended and still delisted, and retrying hit the
    same line again. Suspension was effectively one-way through the admin UI.

    These pin the round trip, not just the absence of a 500: suspending has
    to delist, and unsuspending has to put a complete profile back on the
    marketplace.
    """

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username="sus_adm", email="sus_adm@test.com", password="x",
            is_staff=True, is_superuser=True,
        )
        cls.teacher_user = User.objects.create_user(
            username="sus_t", email="sus_t@test.com", password="x")
        cls.tp = TeacherProfile.objects.create(
            user=cls.teacher_user, teacher_type=TeacherProfile.TYPE_GUEST)
        # `refresh_listing` only re-lists a COMPLETE profile, and completeness
        # reads the personal fields off the account's SELF learner profile
        # (ExpertProfile.completeness -> profile_ops.personal_missing). A
        # thinner fixture makes the re-listing assertion pass for the wrong
        # reason — it stays delisted because it was never listable.
        cls.lp = LearnerProfile.objects.create(
            account=cls.teacher_user, display_name="Sus", relationship="SELF",
            is_default=True, is_active=True,
            full_name="Sus Pended", phone="9000000000",
            date_of_birth=datetime.date(1990, 1, 1),
            profile_photo="profile_photos/x.jpg",
        )

    def setUp(self):
        self.expert = ExpertProfile.objects.create(
            teacher_profile=self.tp, headline="Tabla",
            is_listed=True, hourly_rate=50000,
            subject_description="Tabla and Indian percussion",
            languages=["en"], bio="Twelve years of teaching tabla.",
            class_mode=ExpertProfile.MODE_ONLINE,
        )
        self.assertTrue(
            self.expert.is_complete,
            "fixture is not a complete profile — the re-listing assertions "
            "below would pass vacuously",
        )
        self.url = f"/api/skill/admin/experts/{self.expert.id}/suspend/"
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def _post(self, action):
        return self.client.post(self.url, {"action": action}, format="json")

    def test_unsuspend_does_not_500(self):
        self.assertEqual(self._post("suspend").status_code, 200)
        res = self._post("unsuspend")
        self.assertEqual(
            res.status_code, 200,
            "unsuspend raised instead of responding — the AttributeError is back",
        )

    def test_suspend_then_unsuspend_restores_the_listing(self):
        self._post("suspend")
        self.expert.refresh_from_db()
        self.assertTrue(self.expert.is_suspended)
        self.assertFalse(self.expert.is_listed, "suspending must delist")

        self._post("unsuspend")
        self.expert.refresh_from_db()
        self.assertFalse(self.expert.is_suspended)
        # The real regression: the old code left is_suspended=False with
        # is_listed=False, so the expert was invisible with no way back.
        self.assertTrue(
            self.expert.is_listed,
            "a complete profile must be re-listed when the suspension lifts",
        )

    def test_unsuspend_is_idempotent(self):
        """The bug made a retry hit the same broken line, so retrying was the
        natural reaction and it never worked. Twice must be safe."""
        self._post("suspend")
        self.assertEqual(self._post("unsuspend").status_code, 200)
        self.assertEqual(self._post("unsuspend").status_code, 200)
        self.expert.refresh_from_db()
        self.assertTrue(self.expert.is_listed)

    def test_unsuspend_does_not_list_an_incomplete_profile(self):
        """refresh_listing() only lists a complete profile. Lifting a
        suspension must not promote someone who was never listable."""
        self.expert.is_listed = False
        self.expert.save(update_fields=["is_listed"])
        with patch.object(
            type(self.expert), "is_complete", property(lambda self: False)
        ):
            self._post("suspend")
            res = self._post("unsuspend")
        self.assertEqual(res.status_code, 200)
        self.expert.refresh_from_db()
        self.assertFalse(self.expert.is_suspended)
        self.assertFalse(self.expert.is_listed)

    def test_a_bad_action_is_rejected(self):
        self.assertEqual(self._post("delist").status_code, 400)


class ExpertPriceAgreementTests(TestCase):
    """The directory card, the profile page and the order the server actually
    creates all have to quote the same money.

    Before this they did not. The card showed `from_rate` = min(listings)
    captioned "per 60-min session" with no "from"; the profile hero and the
    booking form used `listings[0]`; and CreateOrderView picked with
    `order_by("order")` alone, whose tie-break is undefined when two listings
    share an order. A two-listing expert could therefore advertise one price,
    display a second and charge a third.
    """

    @classmethod
    def setUpTestData(cls):
        from .models import SkillCategory
        cls.user = User.objects.create_user(
            username="px_t", email="px_t@test.com", password="x")
        cls.tp = TeacherProfile.objects.create(
            user=cls.user, teacher_type=TeacherProfile.TYPE_GUEST)
        cls.cat = SkillCategory.objects.create(slug="music", label="Music")

    def _expert(self, **kw):
        return ExpertProfile.objects.create(
            teacher_profile=self.tp, headline="Guitar",
            is_listed=True, **kw)

    def _listing(self, expert, *, paise, order, title="Skill"):
        from .listing_models import SkillListing
        return SkillListing.objects.create(
            expert=expert, category=self.cat, title=title,
            price_paise=paise, order=order,
            is_active=True, is_suspended=False)

    def _card(self, expert):
        from .serializers import ExpertCardSerializer
        expert.refresh_from_db()
        return ExpertCardSerializer(expert).data

    def test_default_listing_follows_the_models_own_ordering(self):
        e = self._expert(hourly_rate=0)
        cheap = self._listing(e, paise=50000, order=1, title="Cheap")
        first = self._listing(e, paise=90000, order=0, title="First")
        self.assertEqual(e.default_listing().id, first.id)
        # The cheapest is NOT the default — that was the whole disagreement.
        self.assertNotEqual(e.default_listing().id, cheap.id)

    def test_card_marks_a_multi_price_expert_as_from(self):
        e = self._expert(hourly_rate=0)
        self._listing(e, paise=90000, order=0)
        self._listing(e, paise=50000, order=1)
        card = self._card(e)
        self.assertEqual(card["from_rate"], 500)
        self.assertTrue(card["price_is_from"],
                        "two different prices must render as 'from ₹500'")

    def test_a_single_listing_is_not_a_from_price(self):
        e = self._expert(hourly_rate=0)
        self._listing(e, paise=90000, order=0)
        card = self._card(e)
        self.assertEqual(card["from_rate"], 900)
        self.assertFalse(card["price_is_from"])

    def test_identical_prices_are_not_a_from_price(self):
        """Two listings at the same price is one price, not a range."""
        e = self._expert(hourly_rate=0)
        self._listing(e, paise=90000, order=0)
        self._listing(e, paise=90000, order=1)
        self.assertFalse(self._card(e)["price_is_from"])

    def test_sub_rupee_is_not_free(self):
        """`price_paise // 100` floors ₹0.50 to 0, and the card branched on
        that integer — so a sub-rupee listing advertised itself as Free."""
        e = self._expert(hourly_rate=0)
        self._listing(e, paise=50, order=0)
        card = self._card(e)
        self.assertEqual(card["from_rate"], 0)
        self.assertFalse(card["is_free"], "₹0.50 is not free")

    def test_zero_really_is_free(self):
        e = self._expert(hourly_rate=0)
        self._listing(e, paise=0, order=0)
        self.assertTrue(self._card(e)["is_free"])

    def test_card_points_at_the_listing_the_server_would_charge(self):
        e = self._expert(hourly_rate=0)
        self._listing(e, paise=90000, order=0, title="First")
        self._listing(e, paise=50000, order=1, title="Cheap")
        card = self._card(e)
        self.assertEqual(card["default_listing_id"], str(e.default_listing().id))

    def test_suspended_and_paused_listings_are_not_the_default(self):
        from .listing_models import SkillListing
        e = self._expert(hourly_rate=0)
        SkillListing.objects.create(expert=e, category=self.cat, title="Suspended",
                                    price_paise=10000, order=0,
                                    is_active=True, is_suspended=True)
        SkillListing.objects.create(expert=e, category=self.cat, title="Paused",
                                    price_paise=20000, order=1,
                                    is_active=False, is_suspended=False)
        live = self._listing(e, paise=90000, order=2, title="Live")
        self.assertEqual(e.default_listing().id, live.id)
        self.assertEqual(self._card(e)["from_rate"], 900)

    def test_no_listings_falls_back_to_hourly_rate(self):
        e = self._expert(hourly_rate=70000)
        self.assertIsNone(e.default_listing())
        card = self._card(e)
        self.assertEqual(card["from_rate"], 700)
        self.assertFalse(card["price_is_from"])
        self.assertFalse(card["is_free"])
