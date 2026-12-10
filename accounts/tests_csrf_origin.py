"""Tests for the cross-site request check in CookieJWTAuthentication.

The attack these guard against: a logged-in admin opens a page on some other
website, and that page quietly submits a form to our API. The browser sends
the admin's login cookie with it. Before 2026-12-10 the API accepted it, so
the page could, for example, give its author the MODERATOR role.
"""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import Role, UserRole

User = get_user_model()

OUR_SITE = "https://admin.shikshacom.com"
OUR_API = "https://api.shikshacom.com"


@override_settings(
    CORS_ALLOW_ALL_ORIGINS=False,
    CORS_ALLOWED_ORIGINS=[OUR_SITE],
    CSRF_TRUSTED_ORIGINS=[OUR_SITE, OUR_API],
)
class CrossSiteRequestTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email="admin@example.com", username="admin",
            password="pw-12345678!", is_staff=True, is_verified=True,
        )
        self.target = User.objects.create_user(
            email="target@example.com", username="target",
            password="pw-12345678!", is_verified=True,
        )
        Role.objects.get_or_create(name="MODERATOR")
        self.url = f"/api/accounts/admin/users/{self.target.id}/roles/"
        # enforce_csrf_checks makes the test client behave like a browser
        # would towards Django's own CSRF middleware.
        self.client = Client(enforce_csrf_checks=True)
        self.client.cookies["access"] = str(AccessToken.for_user(self.admin))

    def grant(self, **headers):
        return self.client.post(
            self.url,
            data="role=MODERATOR",
            content_type="application/x-www-form-urlencoded",
            **headers,
        )

    def target_is_moderator(self):
        return UserRole.objects.filter(
            user=self.target, role__name="MODERATOR", is_active=True
        ).exists()

    # Requests that must be refused

    def test_form_post_from_another_site_is_refused(self):
        r = self.grant(HTTP_ORIGIN="https://evil.example")
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.target_is_moderator())

    def test_lookalike_domain_is_refused(self):
        # Exact match only: a suffix test would let this through.
        r = self.grant(HTTP_ORIGIN="https://admin.shikshacom.com.evil.example")
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.target_is_moderator())

    def test_null_origin_is_refused(self):
        # Browsers send "null" from sandboxed frames and no-referrer pages.
        r = self.grant(HTTP_ORIGIN="null")
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.target_is_moderator())

    def test_foreign_referer_without_origin_is_refused(self):
        r = self.grant(HTTP_REFERER="https://evil.example/page")
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.target_is_moderator())

    def test_json_delete_from_another_site_is_refused(self):
        r = self.client.delete(self.url, HTTP_ORIGIN="https://evil.example")
        self.assertEqual(r.status_code, 403)

    # Requests that must keep working

    def test_our_own_site_works(self):
        r = self.grant(HTTP_ORIGIN=OUR_SITE)
        self.assertEqual(r.status_code, 201)
        self.assertTrue(self.target_is_moderator())

    def test_our_api_host_works(self):
        r = self.grant(HTTP_ORIGIN=OUR_API)
        self.assertEqual(r.status_code, 201)

    def test_our_referer_without_origin_works(self):
        r = self.grant(HTTP_REFERER=f"{OUR_SITE}/users")
        self.assertEqual(r.status_code, 201)

    def test_no_origin_and_no_referer_works(self):
        # The mobile app and scripts send neither header. A CSRF attack always
        # comes from a browser, which always sends Origin on a POST.
        r = self.grant()
        self.assertEqual(r.status_code, 201)
        self.assertTrue(self.target_is_moderator())

    def test_get_from_another_site_is_not_blocked(self):
        # Reading is not a CSRF risk: the browser won't show another site the
        # response (CORS). Blocking GETs would break links and embeds.
        r = self.client.get("/api/accounts/me/", HTTP_ORIGIN="https://evil.example")
        self.assertEqual(r.status_code, 200)

    def test_anonymous_request_is_not_affected(self):
        # No cookie means no login, so there is nothing to forge.
        anon = Client(enforce_csrf_checks=True)
        r = anon.post(
            "/api/accounts/email/check/",
            data={"email": "nobody@example.com"},
            content_type="application/json",
            HTTP_ORIGIN="https://evil.example",
        )
        self.assertNotEqual(r.status_code, 403)

    @override_settings(CORS_ALLOW_ALL_ORIGINS=True)
    def test_local_allow_all_setting_skips_the_check(self):
        # Only settings_test turns this on, for Vite on random localhost ports.
        r = self.grant(HTTP_ORIGIN="http://localhost:5173")
        self.assertEqual(r.status_code, 201)
