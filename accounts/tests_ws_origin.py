"""Cross-site WebSocket hijacking guard in JWTAuthMiddleware.

The attack: a logged-in user visits some other website, and that page opens
`wss://api.shikshacom.com/ws/updates/`. The login cookie is SameSite=None,
so the browser attaches it, and browsers do not apply CORS to WebSockets —
before 2026-12-10 the socket authenticated as the user and the page could
read their live notifications and chat.

The rule mirrors the REST CSRF check: a foreign or `null` Origin drops the
cookie (anonymous socket), our own sites pass, and NO Origin passes because
only non-browser clients (the mobile app) omit it.
"""
from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken

from accounts.middleware import JWTAuthMiddleware

User = get_user_model()

OUR_SITE = "https://shikshacom.com"


async def _echo_user(scope, receive, send):
    """Accepts, then reports who the middleware decided this socket is."""
    await receive()  # websocket.connect
    await send({"type": "websocket.accept"})
    user = scope["user"]
    await send({
        "type": "websocket.send",
        "text": str(user.id) if user.is_authenticated else "anonymous",
    })
    await receive()  # websocket.disconnect


@override_settings(
    CORS_ALLOW_ALL_ORIGINS=False,
    CORS_ALLOWED_ORIGINS=[OUR_SITE],
    CSRF_TRUSTED_ORIGINS=[OUR_SITE],
)
class WebSocketOriginTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="ws@example.com", username="ws",
            password="pw-12345678!", is_verified=True,
        )
        self.cookie = f"access={AccessToken.for_user(self.user)}".encode()

    def _who(self, origin=None, cookie=True):
        headers = []
        if cookie:
            headers.append((b"cookie", self.cookie))
        if origin is not None:
            headers.append((b"origin", origin.encode()))

        async def run():
            comm = WebsocketCommunicator(
                JWTAuthMiddleware(_echo_user), "/ws/updates/", headers=headers,
            )
            connected, _ = await comm.connect()
            assert connected
            who = await comm.receive_from()
            await comm.disconnect()
            return who

        return async_to_sync(run)()

    def test_our_site_is_signed_in(self):
        self.assertEqual(self._who(OUR_SITE), str(self.user.id))

    def test_no_origin_is_signed_in(self):
        """The mobile app sends the cookie and no Origin."""
        self.assertEqual(self._who(None), str(self.user.id))

    def test_another_site_is_anonymous(self):
        self.assertEqual(self._who("https://evil.example"), "anonymous")

    def test_lookalike_site_is_anonymous(self):
        self.assertEqual(
            self._who("https://shikshacom.com.evil.example"), "anonymous",
        )

    def test_null_origin_is_anonymous(self):
        self.assertEqual(self._who("null"), "anonymous")

    def test_no_cookie_is_anonymous(self):
        self.assertEqual(self._who(OUR_SITE, cookie=False), "anonymous")

    @override_settings(CORS_ALLOW_ALL_ORIGINS=True)
    def test_local_wildcard_setting_allows_any_origin(self):
        self.assertEqual(self._who("http://localhost:5173"), str(self.user.id))
