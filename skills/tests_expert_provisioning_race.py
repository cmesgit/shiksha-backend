# Lazy ExpertProfile provisioning must survive concurrent first requests.
#
# `_get_expert` auto-creates a blank profile for a skill-track teacher who has
# none (accounts that predate ExpertProfile being wired into signup). The
# mobile Skill Dev Home fires several requests at once on first load — e.g.
# /teacher/availability/ and /teacher/students/ in the same second — so two
# of them can both miss the lookup. With check-then-create() every loser hit
# `UNIQUE constraint failed: skills_expertprofile.teacher_profile_id` and the
# app showed "Request failed". Reproduced 2026-12-08 on a local stack.

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Role, TeacherProfile, UserRole
from skills import teacher_views
from skills.models import ExpertProfile

User = get_user_model()


class _MissingLookup:
    """Stands in for `ExpertProfile.objects.filter(...)` as seen by a request
    that lost the race: its lookup ran before the winner's INSERT landed."""

    def first(self):
        return None


class ExpertProvisioningRaceTests(TestCase):
    def setUp(self):
        role, _ = Role.objects.get_or_create(name="TEACHER")
        self.user = User.objects.create_user(
            username="race@x.com", email="race@x.com", password="x")
        UserRole.objects.create(user=self.user, role=role, is_active=True,
                                is_primary=True)
        self.tp = TeacherProfile.objects.create(
            user=self.user, skill_status=TeacherProfile.TRACK_PENDING)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_first_visit_provisions_a_profile(self):
        r = self.client.get("/api/skill/teacher/availability/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(
            ExpertProfile.objects.filter(teacher_profile=self.tp).count(), 1)

    def test_profile_created_between_lookup_and_create_is_not_a_500(self):
        # The winning request already inserted the row...
        winner = ExpertProfile.objects.create(teacher_profile=self.tp)
        # ...but this request's lookup ran before that INSERT was visible.
        with mock.patch.object(ExpertProfile.objects, "filter",
                               return_value=_MissingLookup()):
            ep = teacher_views._get_expert(self.user)
        self.assertEqual(ep.pk, winner.pk)
        self.assertEqual(
            ExpertProfile.objects.filter(teacher_profile=self.tp).count(), 1)

    def test_collision_through_the_endpoint_returns_200(self):
        ExpertProfile.objects.create(teacher_profile=self.tp)
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(self.user)
        with mock.patch.object(ExpertProfile.objects, "filter",
                               return_value=_MissingLookup()):
            r = client.get("/api/skill/teacher/availability/")
        self.assertEqual(r.status_code, 200, r.content)

    def test_faculty_only_teacher_still_gets_no_profile(self):
        self.tp.skill_status = TeacherProfile.TRACK_LOCKED
        self.tp.save(update_fields=["skill_status"])
        r = self.client.get("/api/skill/teacher/availability/")
        self.assertEqual(r.status_code, 403, r.content)
        self.assertFalse(
            ExpertProfile.objects.filter(teacher_profile=self.tp).exists())
