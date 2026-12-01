"""Throwaway settings for the end-to-end run. NOT part of the repository.

Local sqlite file, in-memory channel layer and cache (single process), plain HTTP, the dev
LiveKit server, and the collaboration canonical URL set to exactly the base the companion
will sign DPoP proofs against.
"""
import os

from config.settings_test import *  # noqa: F401,F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": os.environ["E2E_DB"]}}

# Overridable because a developer box often already has a dev server on 8000 —
# this one had one up for 30 hours. It must stay the EXACT base the companion
# signs DPoP proofs against (it is the `htu`), so every consumer reads the same
# variable: `settings_e2e`, `lib.Browser` and `run.py`.
BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8000")
COLLABORATION_CANONICAL_URL = BASE + "/api/sessions/collaboration/v1"
ORIGIN = "http://localhost:5173"
COLLABORATION_ALLOWED_ORIGINS = [ORIGIN]
CSRF_TRUSTED_ORIGINS = [ORIGIN]
CORS_ALLOWED_ORIGINS = [ORIGIN]
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "testserver"]

# Plain HTTP: no Secure cookies, no cookie domain.
COOKIE_DOMAIN = None
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SESSION_COOKIE_DOMAIN = None
CSRF_COOKIE_DOMAIN = None
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

LIVEKIT_URL = "ws://127.0.0.1:7880"
LIVEKIT_API_KEY = "devkey"
LIVEKIT_API_SECRET = "secret"

# Quiet: no email sending, no analytics.
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
