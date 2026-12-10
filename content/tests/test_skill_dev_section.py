# PLACEMENT: backend/content/tests/test_skill_dev_section.py
#
#     python manage.py test content.tests.test_skill_dev_section
#
# Same shape as test_download_app_section.py's DownloadAppSectionTest — the
# migration that makes the "Learn a skill from someone who does it" homepage
# band real (design_handoff_homepage_v5 §3.4, Phase 1).

from django.test import TestCase

from content.models import HomeSectionOrder


class SkillDevSectionTest(TestCase):
    def test_is_not_in_sections_with_list_items(self):
        """Static copy through v5 Phase 1-5 (homeData.js) — no HomeListItem
        rows, so the admin editor must not offer the list panel for it."""
        from content.models import SECTIONS_WITH_LIST_ITEMS, HomeSection
        self.assertNotIn(HomeSection.SKILL_DEV, SECTIONS_WITH_LIST_ITEMS)

    def test_the_value_fits_the_column(self):
        """`section` is max_length=24 across four models."""
        from content.models import HomeSection
        self.assertLessEqual(len(HomeSection.SKILL_DEV.value), 24)

    def test_the_migration_appends_an_order_row_without_renumbering(self):
        """Note: THE POINT. Without a HomeSectionOrder row the band can never
        render — ShikshaHome.jsx builds its list from the order endpoint —
        and `reorder/` 400s on a set that omits it. Appending rather than
        inserting is what stops an existing arrangement being reshuffled."""
        import importlib

        from django.apps import apps as real_apps

        HomeSectionOrder.objects.all().delete()
        HomeSectionOrder.objects.create(section="hero", order=0)
        HomeSectionOrder.objects.create(section="cta", order=1)

        mod = importlib.import_module(
            "content.migrations.0051_skill_dev_section_order")
        mod.add_row(real_apps, None)

        row = HomeSectionOrder.objects.get(section="skill_dev")
        self.assertEqual(row.order, 2, "should append, not insert")
        self.assertTrue(row.is_visible)
        # the pre-existing arrangement is untouched
        self.assertEqual(HomeSectionOrder.objects.get(section="hero").order, 0)
        self.assertEqual(HomeSectionOrder.objects.get(section="cta").order, 1)

    def test_the_migration_is_idempotent(self):
        import importlib

        from django.apps import apps as real_apps

        mod = importlib.import_module(
            "content.migrations.0051_skill_dev_section_order")
        mod.add_row(real_apps, None)
        mod.add_row(real_apps, None)
        self.assertEqual(
            HomeSectionOrder.objects.filter(section="skill_dev").count(), 1)

    def test_public_order_endpoint_returns_it(self):
        """The public endpoint ShikshaHome.jsx actually reads from."""
        from rest_framework.test import APIClient

        client = APIClient()
        res = client.get("/api/content/home-section-order/")
        self.assertEqual(res.status_code, 200, res.data)
        sections = [row["section"] for row in res.data]
        self.assertIn("skill_dev", sections)

    def test_reorder_endpoint_accepts_it_in_the_full_set(self):
        """The admin `reorder` action validates its payload against the
        existing HomeSectionOrder row set — this is the same guarantee
        ticker_band's/download_app's migrations exist for, proved end to end
        rather than just asserted against the row count."""
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient

        User = get_user_model()
        staff = User.objects.create_user(
            username="skilldev-admin", email="skilldev-admin@test.com",
            password="x", is_staff=True,
        )
        sections = list(
            HomeSectionOrder.objects.order_by("order").values_list("section", flat=True)
        )
        self.assertIn("skill_dev", sections)

        client = APIClient()
        client.force_authenticate(user=staff)
        res = client.post(
            "/api/content/admin/home-section-order/reorder/",
            {"sections": sections},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)

    def test_reorder_endpoint_400s_on_a_partial_set(self):
        """A payload that omits skill_dev (e.g. a stale admin tab opened
        before this section existed) must be refused, not silently accepted
        and drop the section from the homepage — CLAUDE.md rule 16."""
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient

        User = get_user_model()
        staff = User.objects.create_user(
            username="skilldev-admin-2", email="skilldev-admin-2@test.com",
            password="x", is_staff=True,
        )
        sections = list(
            HomeSectionOrder.objects
            .exclude(section="skill_dev")
            .order_by("order")
            .values_list("section", flat=True)
        )

        client = APIClient()
        client.force_authenticate(user=staff)
        res = client.post(
            "/api/content/admin/home-section-order/reorder/",
            {"sections": sections},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("skill_dev", res.data.get("missing", []))
