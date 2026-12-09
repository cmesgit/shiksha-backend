"""Admin strikes screen: /api/skill/admin/strikes/ (skills/strikes_admin_views.py)."""
import datetime

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import LearnerProfile, Role, TeacherProfile, User, UserRole

from .models import ExpertProfile, SkillSession

D = datetime.timedelta(days=1)


class AdminStrikesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Role.objects.get_or_create(name="ADMIN")
        cls.admin = User.objects.create_user(username="sa_admin", email="sa_admin@test.com", password="x", is_staff=True)
        UserRole.objects.create(user=cls.admin, role=Role.objects.get(name="ADMIN"), is_active=True, is_primary=True)
        tu = User.objects.create_user(username="sa_t", email="sa_t@test.com", password="x")
        tp = TeacherProfile.objects.create(user=tu, teacher_type=TeacherProfile.TYPE_GUEST)
        cls.expert = ExpertProfile.objects.create(teacher_profile=tp, headline="Tabla", is_listed=True)
        lu = User.objects.create_user(username="sa_l", email="sa_l@test.com", password="x")
        cls.learner = LearnerProfile.objects.create(account=lu, display_name="Asha", is_default=True)
        cls.nobody = User.objects.create_user(username="sa_n", email="sa_n@test.com", password="x")

    def pen(self, party, days_ago=1, kind=SkillSession.PENALTY_LATE_CANCEL, waived=False):
        return SkillSession.objects.create(
            expert=self.expert, learner_profile=self.learner, contact_mode="session", slot_key="0-0",
            status=SkillSession.STATUS_CANCELLED, scheduled_for=timezone.now() - days_ago * D,
            penalty_party=party, penalty_kind=kind, penalty_at=timezone.now() - days_ago * D,
            penalty_waived=waived,
        )

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_non_admin_is_refused(self):
        self.assertEqual(self.client_for(self.nobody).get("/api/skill/admin/strikes/").status_code, 403)

    def test_people_show_what_their_penalties_triggered(self):
        for d in (1, 2, 3):
            self.pen("expert", d)
        self.pen("learner", 1)
        self.pen("learner", 40)            # outside the 30-day window: not active
        r = self.client_for(self.admin).get("/api/skill/admin/strikes/")
        self.assertEqual(r.status_code, 200)
        people = {p["party"]: p for p in r.data["people"]}
        self.assertEqual(people["expert"]["active"], 3)
        self.assertTrue(people["expert"]["cancels_often"])
        self.assertIsNotNone(people["expert"]["hidden_until"])
        self.assertEqual(people["learner"]["active"], 1)
        self.assertIsNone(people["learner"]["paused_until"])
        self.assertEqual(r.data["counts"]["hidden"], 1)
        self.assertEqual(len(r.data["records"]), 4)          # active only by default
        self.assertEqual(len(self.client_for(self.admin).get(
            "/api/skill/admin/strikes/?show=all").data["records"]), 5)

    def test_party_filter_and_search(self):
        self.pen("expert"); self.pen("learner")
        r = self.client_for(self.admin).get("/api/skill/admin/strikes/?party=learner")
        self.assertEqual({x["party"] for x in r.data["records"]}, {"learner"})
        r = self.client_for(self.admin).get("/api/skill/admin/strikes/?q=asha")
        self.assertEqual([p["party"] for p in r.data["people"]], ["learner"])
        # records match the person the penalty is against, not the other side
        self.assertEqual({x["party"] for x in r.data["records"]}, {"learner"})
        r = self.client_for(self.admin).get("/api/skill/admin/strikes/?q=sa_t@")
        self.assertEqual({x["party"] for x in r.data["records"]}, {"expert"})

    def test_waive_lifts_the_hide_and_restore_brings_it_back(self):
        s = [self.pen("expert", d) for d in (1, 2, 3)][0]
        c = self.client_for(self.admin)
        r = c.post(f"/api/skill/admin/strikes/{s.id}/", {"action": "waive"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["record"]["waived"])
        self.assertEqual(r.data["standing"]["active"], 2)
        self.assertIsNone(r.data["standing"]["hidden_until"])
        self.assertTrue(r.data["standing"]["cancels_often"])
        listed = c.get("/api/skill/admin/strikes/?show=waived").data["records"]
        self.assertEqual([x["session_id"] for x in listed], [str(s.id)])
        r = c.post(f"/api/skill/admin/strikes/{s.id}/", {"action": "restore"})
        self.assertEqual(r.data["standing"]["active"], 3)
        self.assertIsNotNone(r.data["standing"]["hidden_until"])

    def test_bad_requests(self):
        c = self.client_for(self.admin)
        s = self.pen("learner")
        self.assertEqual(c.post(f"/api/skill/admin/strikes/{s.id}/", {"action": "delete"}).status_code, 400)
        clean = SkillSession.objects.create(expert=self.expert, learner_profile=self.learner, contact_mode="session",
                                            slot_key="0-0", status=SkillSession.STATUS_COMPLETED,
                                            scheduled_for=timezone.now())
        self.assertEqual(c.post(f"/api/skill/admin/strikes/{clean.id}/", {"action": "waive"}).status_code, 404)
