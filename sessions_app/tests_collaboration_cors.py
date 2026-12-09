"""The browser plane must survive a CORS preflight.

🔴 Why this file exists. Every unsafe collaboration route requires an
`Idempotency-Key` header, and the app is served from a DIFFERENT origin than
this API in every deployed environment (www/app/teacher.shikshacom.com against
api.shikshacom.com). A cross-origin request carrying a header that is not on
`Access-Control-Allow-Headers` is refused by the browser BEFORE it is sent, so
nothing reaches Django and nothing appears in any log — the call just fails as
a CORS error in the console.

That is exactly what happened: `POST /bindings/` failed for every real browser
while the whole Python e2e suite passed, because `requests` does not preflight.
Found only by driving the real app in a real browser (RC-018).
"""
from django.conf import settings
from django.test import TestCase

from sessions_app.collaboration import auth as collab_auth

ORIGIN = "https://app.shikshacom.com"


class CollaborationPreflightTests(TestCase):
    def test_idempotency_key_is_allowed(self):
        self.assertIn("idempotency-key", [h.lower() for h in settings.CORS_ALLOW_HEADERS])

    def test_preflight_allows_every_header_the_browser_plane_sends(self):
        """The real check: ask the middleware, the way a browser does."""
        res = self.client.options(
            "/api/sessions/collaboration/v1/bindings/",
            HTTP_ORIGIN=ORIGIN,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type,x-csrftoken,idempotency-key",
        )
        self.assertEqual(res.status_code, 200)
        allowed = {
            h.strip().lower()
            for h in res.headers.get("Access-Control-Allow-Headers", "").split(",")
        }
        for header in ("content-type", "x-csrftoken", "idempotency-key"):
            self.assertIn(header, allowed, f"{header} would be refused before it is sent")

    def test_the_header_the_server_demands_is_the_one_allowed(self):
        """Keeps the two in step: if the guard is renamed, this fails."""
        demanded = getattr(collab_auth, "IDEMPOTENCY_HEADER", "Idempotency-Key")
        self.assertIn(
            demanded.lower().replace("http_", "").replace("_", "-"),
            [h.lower() for h in settings.CORS_ALLOW_HEADERS],
        )
