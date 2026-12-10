from urllib.parse import urlsplit

from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken

from .revocation import is_revoked


# Methods that change something. GET/HEAD/OPTIONS must never change data, so
# they don't need the origin check.
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _allowed_origins():
    """The sites that may send logged-in requests: our own front-end apps and
    the API host itself. Exact matches only, never a suffix test."""
    return set(getattr(settings, "CORS_ALLOWED_ORIGINS", ()) or ()) | set(
        getattr(settings, "CSRF_TRUSTED_ORIGINS", ()) or ()
    )


def _origin_of(url):
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def check_request_origin(request):
    """Stop other websites from acting as a logged-in user (CSRF).

    Login is a cookie, and the browser attaches it to requests that ANY site
    starts, for example a hidden form that posts to our API. DRF does not
    check CSRF for us (it only does that inside SessionAuthentication, which
    we don't use), so before 2026-12-10 such a form was accepted.

    Browsers always say which site started a POST/PUT/PATCH/DELETE in the
    `Origin` header, so we refuse the request when that site isn't ours.

    - No `Origin`: we look at `Referer` instead.
    - Neither header: the caller is not a browser (the mobile app, scripts),
      and a CSRF attack always comes from a browser, so we let it through.
    - `Origin: null` (sandboxed frames, some redirects) is refused.
    """
    if request.method not in UNSAFE_METHODS:
        return
    # settings_test.py turns this on for local work with Vite on random
    # localhost ports. It is never on in dev or prod.
    if getattr(settings, "CORS_ALLOW_ALL_ORIGINS", False):
        return

    origin = request.headers.get("Origin")
    if origin is None:
        referer = request.headers.get("Referer")
        if not referer:
            return
        origin = _origin_of(referer)

    if origin not in _allowed_origins():
        # Don't echo the rejected origin back.
        raise PermissionDenied("This request did not come from a Shikshacom site.")


class CookieJWTAuthentication(JWTAuthentication):
    def authenticate(self, request):
        raw_token = request.COOKIES.get("access")

        if raw_token is None:
            return None

        try:
            validated_token = self.get_validated_token(raw_token)
        except InvalidToken:
            #  IMPORTANT FIX:
            # Do NOT raise here.
            # Just return None so request continues.
            return None

        # Sessions & devices: "Revoke" has to end the session *now*, not
        # whenever this stateless access token happens to expire (up to an hour
        # later). Revoked session ids are held in Redis for exactly the access
        # token's lifetime, so this is one cache GET and no database query.
        # Treated the same as a bad token — anonymous, not an exception — to
        # match the behaviour above. Tokens issued before session tracking
        # existed carry no `sid` and are unaffected.
        if is_revoked(validated_token.get("sid")):
            return None

        # get_user() raises AuthenticationFailed when the token is perfectly
        # valid but its subject can't be used — "User not found" (the row is
        # gone) or "User is inactive". Because that propagated, a browser
        # holding such a cookie got 401 on EVERY endpoint, including the two it
        # needs to recover: /accounts/login/ and /accounts/logout/. AllowAny
        # never got a look in, since authentication runs first. The user could
        # not log in, could not log out, and had no way to clear an httpOnly
        # cookie from the UI — the account was unreachable until they manually
        # cleared site data.
        #
        # That is reachable in normal operation, not just in theory: SignupView
        # hard-deletes unverified accounts older than 24h, so anyone still
        # holding an access cookie for one gets locked out this way.
        #
        # Anonymous is the correct answer — same treatment this class already
        # gives a malformed token and a revoked session. Protected endpoints
        # still 401 (via IsAuthenticated), and public ones work again.
        try:
            user = self.get_user(validated_token)
        except AuthenticationFailed:
            return None

        # Only a request that would really be logged in needs this check. An
        # anonymous request can't do anything a CSRF attack would want.
        check_request_origin(request)

        return user, validated_token
