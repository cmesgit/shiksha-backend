"""Throwaway settings for the end-to-end run. NOT part of the repository.

Local sqlite file, in-memory channel layer and cache (single process), plain HTTP, the dev
LiveKit server, and the collaboration canonical URL set to exactly the base the companion
will sign DPoP proofs against.
"""
import os

from config.settings_test import *  # noqa: F401,F403

DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": os.environ["E2E_DB"],
    # Note: Without these the run fails intermittently with "database is locked",
    # surfacing as a 500 on whichever request lost the race — which reads as a
    # bug in that endpoint. The device heartbeat (2s), the host-binding
    # heartbeat (2s) and the browsers all write concurrently against one sqlite
    # file served by a threaded daphne. WAL lets readers and the writer coexist;
    # the timeout makes a contended write wait rather than fail immediately.
    #
    # Note: `transaction_mode: IMMEDIATE` is the one that actually fixes it, and it
    # is not obvious why. WAL and a 30s busy timeout are not enough on their
    # own: SQLite returns SQLITE_BUSY *immediately*, without consulting the
    # timeout, when a deferred transaction that already holds a read lock tries
    # to upgrade to a write. Taking the write lock up front makes the contended
    # case wait like any other.
    "OPTIONS": {
        "timeout": 30,
        "init_command": "PRAGMA journal_mode=WAL;",
        "transaction_mode": "IMMEDIATE",
    },
}}

# Overridable because a developer box often already has a dev server on 8000 —
# this one had one up for 30 hours. It must stay the EXACT base the companion
# signs DPoP proofs against (it is the `htu`), so every consumer reads the same
# variable: `settings_e2e`, `lib.Browser` and `run.py`.
BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8000")
COLLABORATION_CANONICAL_URL = BASE + "/api/sessions/collaboration/v1"
ORIGIN = "http://localhost:5173"
# RC-016 in real browsers: the student dashboard on 5173, the teacher dashboard on 5174.
# 127.0.0.1:5175/5176 are a second student/teacher app on their own host, so one browser can hold two people
# (cookies are per host, not per port).
_ORIGINS = [ORIGIN, "http://localhost:5174", "http://127.0.0.1:5175", "http://127.0.0.1:5176"]
COLLABORATION_ALLOWED_ORIGINS = _ORIGINS
CSRF_TRUSTED_ORIGINS = _ORIGINS
CORS_ALLOWED_ORIGINS = _ORIGINS
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "testserver"]

# Plain HTTP: no Secure cookies, no cookie domain.
COOKIE_DOMAIN = None
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SESSION_COOKIE_DOMAIN = None
CSRF_COOKIE_DOMAIN = None
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

# What the backend hands the app (and uses for its own roster calls). The `reconnect` round
# points it at relay.py so the app's signalling can be cut; the simulated browsers in run.py
# connect to LiveKit directly either way.
LIVEKIT_URL = os.environ.get("E2E_LIVEKIT_URL", "ws://127.0.0.1:7880")
LIVEKIT_API_KEY = "devkey"
LIVEKIT_API_SECRET = "secret"

# Quiet: no email sending, no analytics.
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
