# PLACEMENT: backend/content/tests/test_download_app_section.py
#
#     python manage.py test content.tests.test_download_app_section
#
# Same shape as test_ticker.py's TickerBandSectionTest — the migration that
# makes the "Get the app" homepage band real.

from django.test import TestCase

from content.models import HomeSectionOrder


class DownloadAppSectionTest(TestCase):
    def test_is_not_in_sections_with_list_items(self):
        """Block-only (heading/body/CTA from HomeContentBlock), same shape as
        CTA/HERO — no HomeListItem rows, so the admin editor must not offer
        the list panel for it."""
        from content.models import SECTIONS_WITH_LIST_ITEMS, HomeSection
        self.assertNotIn(HomeSection.DOWNLOAD_APP, SECTIONS_WITH_LIST_ITEMS)

    def test_the_value_fits_the_column(self):
        """`section` is max_length=24 across four models."""
        from content.models import HomeSection
        self.assertLessEqual(len(HomeSection.DOWNLOAD_APP.value), 24)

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
            "content.migrations.0048_download_app_section_order")
        mod.add_row(real_apps, None)

        row = HomeSectionOrder.objects.get(section="download_app")
        self.assertEqual(row.order, 2, "should append, not insert")
        self.assertTrue(row.is_visible)
        # the pre-existing arrangement is untouched
        self.assertEqual(HomeSectionOrder.objects.get(section="hero").order, 0)
        self.assertEqual(HomeSectionOrder.objects.get(section="cta").order, 1)

    def test_the_migration_is_idempotent(self):
        import importlib

        from django.apps import apps as real_apps

        mod = importlib.import_module(
            "content.migrations.0048_download_app_section_order")
        mod.add_row(real_apps, None)
        mod.add_row(real_apps, None)
        self.assertEqual(
            HomeSectionOrder.objects.filter(section="download_app").count(), 1)

    def test_reorder_endpoint_accepts_it_in_the_full_set(self):
        """The admin `reorder` action validates its payload against the
        existing HomeSectionOrder row set — this is the same guarantee
        ticker_band's migration exists for, proved end to end rather than
        just asserted against the row count."""
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient

        User = get_user_model()
        staff = User.objects.create_user(
            username="dlapp-admin", email="dlapp-admin@test.com",
            password="x", is_staff=True,
        )
        sections = list(
            HomeSectionOrder.objects.order_by("order").values_list("section", flat=True)
        )
        self.assertIn("download_app", sections)

        client = APIClient()
        client.force_authenticate(user=staff)
        res = client.post(
            "/api/content/admin/home-section-order/reorder/",
            {"sections": sections},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
