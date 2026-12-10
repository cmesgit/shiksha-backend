# config/settings_base.py
import os
from pathlib import Path
from datetime import timedelta
from corsheaders.defaults import default_headers
from dotenv import load_dotenv
MATERIAL_MAX_FILE_SIZE_MB = int(os.getenv("MATERIAL_MAX_FILE_SIZE_MB", "50"))
# CC-012 (Communication Center closure — Stage C): a chat attachment is
# exchanged in a live conversation, not a course's study-material library,
# so its ceiling is deliberately much smaller than MATERIAL_MAX_FILE_SIZE_MB.
CHAT_MAX_ATTACHMENT_MB = int(os.getenv("CHAT_MAX_ATTACHMENT_MB", "15"))
# Temporary file sharing: a chat attachment auto-expires (soft-deletes) this
# many days after upload — see chat.tasks.expire_old_attachments.
CHAT_ATTACHMENT_EXPIRY_DAYS = int(os.getenv("CHAT_ATTACHMENT_EXPIRY_DAYS", "7"))
# Forum question/post attachments — a forum upload is closer to a chat
# attachment than a course material, so it shares the smaller ceiling.
FORUM_MAX_ATTACHMENT_MB = int(os.getenv("FORUM_MAX_ATTACHMENT_MB", "15"))

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.getenv("SECRET_KEY", "django-insecure-fallback")
DEBUG = os.getenv("DJANGO_DEBUG", "False") == "True"

AUTH_USER_MODEL = "accounts.User"

# Password strength is enforced wherever validate_password() is called
# (signup, change-password, password reset). Without this, those checks are
# no-ops. Min length 8 matches the frontend's client-side guard.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
     "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sitemaps',
    'rest_framework',
    'accounts.apps.AccountsConfig',
    "courses",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "enrollments",
    "payments",
    "assignments",
    "quizzes",
    "materials",
    "django_extensions",
    "livestream.apps.LivestreamConfig",
    "dashboard",
    "activity.apps.ActivityConfig",
    "sessions_app",
    "channels",
    "skills",
    "global_settings",
    "chat",
    "forum",
    "documents",
    "notifications",
    "content",
    "news",
    "scholarship.apps.ScholarshipConfig",
    # counseling has migrations, seed data and mounted URLs but was
    # missing here (likely a server-side settings edit that never made it
    # back to the repo — see settings.py.save.1). Required by
    # notifications.tasks.send_session_reminders.
    "counseling",
    # Device-token storage for push. Listed UNCONDITIONALLY, and deliberately:
    # the app must be able to register a token before the Firebase credential
    # reaches a box, otherwise the first deploy has nowhere to put tokens and
    # every device has to be re-registered later. Sending is what degrades
    # when the credential is missing, not storing. See FIREBASE_APP below.
    "fcm_django",
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('DB_NAME'),
        'USER': os.getenv('DB_USER'),
        'PASSWORD': os.getenv('DB_PASSWORD'),
        'HOST': os.getenv('DB_HOST'),
        'PORT': os.getenv('DB_PORT'),
        # Reuse connections across requests instead of reconnecting each time.
        # Health checks guard against handing a request a connection Postgres
        # already dropped (e.g. after a restart or idle timeout).
        'CONN_MAX_AGE': int(os.getenv('DB_CONN_MAX_AGE', '60')),
        'CONN_HEALTH_CHECKS': True,
    }
}

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
MEDIA_URL = "/media/"
MEDIA_ROOT = os.path.join(BASE_DIR, "media")

# Whether nginx sits in front of this process and understands
# X-Accel-Redirect (config/media_views.py's secure_media_view relies on
# it to hand private-file bytes off to nginx's internal-only location
# instead of streaming them through a Django worker). True for the real
# dev/prod deployment; settings_test overrides this to False since local
# `manage.py runserver`/test runs have no nginx in front at all.
MEDIA_SERVED_BY_NGINX = True

# Bunny Edge Storage (config/bunny_storage.py) — separate product/credentials
# from the BUNNY_* video (Stream) settings below. Falls back to local disk
# when unset, so dev/test environments without a real Bunny Storage Zone
# keep working exactly as before this was added.
BUNNY_STORAGE_ZONE = os.getenv("BUNNY_STORAGE_ZONE", "")
BUNNY_STORAGE_API_KEY = os.getenv("BUNNY_STORAGE_API_KEY", "")
BUNNY_STORAGE_HOSTNAME = os.getenv("BUNNY_STORAGE_HOSTNAME", "storage.bunnycdn.com")
# The public-facing Pull Zone hostname in front of the Storage Zone above —
# deliberately a DIFFERENT variable from BUNNY_CDN_HOST (used by the video/
# Stream code in skills/views_intro_video.py, skills/listing_intro_video.py,
# courses/views_recordings.py). Storage and Stream are separate Bunny
# products, each needs its own Pull Zone; reusing BUNNY_CDN_HOST here would
# silently break video CDN links the moment someone points it at a storage
# pull zone instead.
BUNNY_STORAGE_CDN_HOST = os.getenv("BUNNY_STORAGE_CDN_HOST", "")

# Bunny ACCOUNT-level API key, used only to purge a URL from the CDN edge after
# the object is deleted from Edge Storage.
#
# This is a THIRD, separate credential — not BUNNY_STORAGE_API_KEY (the storage
# zone key) and not BUNNY_API_KEY (a Stream *library* key). Both of those were
# tested against https://api.bunny.net/purge and answer 401; only the account
# key from Bunny's dashboard (Account Settings → API) can purge.
#
# Why it matters: deleting from Edge Storage makes the ORIGIN 404 but the pull
# zone keeps serving its cached copy — measured still 200 more than a minute
# later, with no sign of expiring. Since these files are served with no
# authentication at all, an un-purged delete leaves the file downloadable by
# anyone who ever had the URL. Without this key set, deletion is only partial
# and BunnyStorage.delete() says so in the log.
BUNNY_ACCOUNT_API_KEY = os.getenv("BUNNY_ACCOUNT_API_KEY", "")

_using_bunny_storage = bool(BUNNY_STORAGE_ZONE and BUNNY_STORAGE_API_KEY)
if not _using_bunny_storage:
    import warnings
    warnings.warn(
        "BUNNY_STORAGE_ZONE/BUNNY_STORAGE_API_KEY are not set — CMS media "
        "(images, uploads) will be written to local disk instead of "
        "BunnyCDN. Fine for local dev/test; if this fires on a real "
        "deployment, uploads there are not CDN-served and won't survive a "
        "redeploy that doesn't preserve the media/ directory.",
        RuntimeWarning,
        stacklevel=1,
    )

STORAGES = {
    "default": (
        {"BACKEND": "config.bunny_storage.BunnyStorage"}
        if _using_bunny_storage
        else {"BACKEND": "config.secure_local_storage.SecureLocalStorage"}
    ),
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

DATA_UPLOAD_MAX_MEMORY_SIZE = 52428800
FILE_UPLOAD_MAX_MEMORY_SIZE = 52428800

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=60),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "accounts.authentication.CookieJWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    # Exactly one proxy (nginx) sits in front of Django on both boxes, and it
    # sends `X-Forwarded-For $proxy_add_x_forwarded_for` — i.e. it APPENDS
    # the real address to whatever the client sent. With NUM_PROXIES unset,
    # DRF keyed every throttle on the WHOLE header, so a client sending a
    # random X-Forwarded-For got a fresh bucket per request: the login,
    # signup and public-quiz limits could all be bypassed. 1 = take the last
    # entry, the one nginx wrote. Verified 2026-12-09: no CDN in front.
    "NUM_PROXIES": 1,
    "DEFAULT_THROTTLE_RATES": {
        # Per-IP. Deliberately generous: schools and families share one NAT
        # address, so a tight per-IP cap locks out a whole class at 9am while
        # an attacker with a few IPs barely notices. The per-ACCOUNT limit
        # below is what actually makes guessing one password expensive.
        "login": "20/min",
        "login_account": "10/min",
        "signup": "10/hour",
        # Google sign-in. Looser than "signup" because it also covers repeat
        # LOGINS, not just account creation, but tighter than "login" since
        # every call costs an outbound verification against Google.
        "oauth": "20/hour",
        "resend_verification": "3/hour",
        "password_reset_request": "5/hour",
        "password_reset_verify": "10/hour",
        # PIN guesses on profile-switch — a 4-6 digit PIN with no rate
        # limit at all is brute-forceable within seconds.
        "pin_verify": "10/min",
        # Forum anti-abuse: cap how fast a single user can create content
        # or file reports (spam / flood protection).
        "forum_post": "20/hour",
        "forum_comment": "60/hour",
        "forum_report": "30/hour",
        # Explore library anti-abuse.
        "documents_upload": "30/hour",
        "documents_report": "30/hour",
        # View / download counters. These are AllowAny by necessity — a
        # visitor reading a public document is not signed in — and the
        # default Browse sort is Trending, which ranks on view_count. The
        # per-viewer dedup in documents/views.py is the real defence; this
        # is the ceiling on how fast someone can work through many documents
        # or rotate identities. Generous enough that a pupil clicking
        # through a reading list never meets it.
        "explore_count": "120/hour",
        # Quiz builder's AI question drafting — costs real money per call.
        "quiz_ai_generate": "10/hour",
        # Scholarship question-bank AI drafting — same reasoning as above.
        "scholarship_ai_generate": "10/hour",
        # General Studies page's AI assist — public, no auth gate, so this
        # is the only thing standing between an anonymous visitor and
        # unlimited OpenAI spend on our key.
        "general_studies_ai": "5/hour",
        # Anonymous "notify me when {board} launches" lead capture — the
        # only unauthenticated write endpoint in the app, so throttled hard.
        "board_notify": "5/hour",
        # Public agreement-letter GET (signup screen) — was the only AllowAny
        # endpoint in accounts/ with no throttle at all.
        "agreement_public": "60/hour",
        # Public faculty-signup option lists (static taxonomy, no user data).
        "faculty_choices": "120/hour",
        # The /contact page's enquiry form. Looser than board_notify because a
        # genuine sender may reasonably send two or three messages, and because
        # schools and families share one NAT address — the same reasoning as
        # the login limits above. Spam is caught by the honeypot, not by this.
        "contact_form": "10/hour",
        # Public Quiz Hub. Starting an attempt is the only anonymous endpoint
        # in the app that WRITES on every call — one PublicAttempt plus one
        # PublicAttemptAnswer per served question, so ~11 rows a call. Without
        # a cap it is trivially floodable by anyone with curl.
        #
        # 100/hour rather than something tight, for the NAT reason the login
        # limits above spell out: a school lab shares one address, and 40
        # students doing two sets each in a period is 80 legitimate starts.
        # A single learner cannot approach it — these are 10-minute papers.
        "quiz_attempt_start": "100/hour",
        # Submitting writes no new rows (it updates the snapshot in place) and
        # is refused outright on an already-submitted attempt, so it is the
        # less dangerous of the two. It stays bounded anyway, and above the
        # start rate so a genuine attempt can never be throttled at the point
        # where the learner would lose their answers.
        "quiz_attempt_submit": "200/hour",
    },
}

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SAMESITE = "None"
CSRF_COOKIE_SAMESITE = "None"
COOKIE_DOMAIN = os.getenv("COOKIE_DOMAIN", ".shikshacom.com")

# ── Shiksha Remote: device credential trust (RC-007) ──────────────────────
# deployment-rollout.md requires a "separate signing key for control/device
# tokens", distinct from SimpleJWT's and LiveKit's. Unset falls back to a
# value DERIVED from SECRET_KEY rather than SECRET_KEY itself, so a
# deployment that forgets it still does not reuse the session-signing secret
# verbatim — but production must set it.
COLLABORATION_DEVICE_KEY = os.getenv("COLLABORATION_DEVICE_KEY", "")

# 🔴 The Ed25519 PEM that signs control activation tickets and leases
# (RC-008). Distinct from COLLABORATION_DEVICE_KEY by purpose: that one is a
# symmetric HMAC key the server uses to recognise its own device tokens,
# this is an asymmetric key a companion can PIN and verify without holding
# any secret of ours. Unset falls back to a key DERIVED from SECRET_KEY, so
# development works and a forgetful deployment still does not sign control
# authority with the session secret verbatim — but production must set it,
# and rotating SECRET_KEY while it is unset invalidates every live grant.
COLLABORATION_CONTROL_SIGNING_KEY = os.getenv(
    "COLLABORATION_CONTROL_SIGNING_KEY", ""
)

# 🔴 The canonical origin DPoP proofs are validated against (RFC 9449 `htu`).
# Deliberately configured, never derived from Host/X-Forwarded-* — those are
# attacker-influenced, and `htu` is the field that stops a proof captured for
# one endpoint being replayed against another.
# It must include the route prefix: proofs are checked against this + "pairings/"
# etc., and the companion signs its full --api-base URL. 🔴 Found 2026-12-10: the
# old default (origin only) refused every device call in production.
COLLABORATION_CANONICAL_URL = os.getenv(
    "COLLABORATION_CANONICAL_URL",
    "https://api.shikshacom.com/api/sessions/collaboration/v1",
)

# The oldest companion build allowed to connect. Empty means "no floor".
# deployment-rollout.md makes this the server-side kill switch for a
# vulnerable client — it can refuse a build, but it can never force an
# unattended install.
COLLABORATION_MINIMUM_COMPANION_VERSION = os.getenv(
    "COLLABORATION_MINIMUM_COMPANION_VERSION", ""
)

# ── Google sign-in ───────────────────────────────────────────────────────
# The OAuth 2.0 Web-application client id from Google Cloud. Empty by default:
# with no value the verifier REFUSES rather than falling back to an unchecked
# audience, so an unconfigured deployment cannot accidentally accept tokens
# minted for some other application. See accounts/oauth_google.py.
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
SESSION_COOKIE_DOMAIN = COOKIE_DOMAIN
CSRF_COOKIE_DOMAIN = COOKIE_DOMAIN

# The marketing site's own domain (not this API's), for building absolute
# frontend URLs from backend code — e.g. sitemap.xml, whose <loc> entries
# must point at the frontend host, never at api.shikshacom.com.
FRONTEND_BASE_URL = os.getenv("FRONTEND_BASE_URL", "https://www.shikshacom.com")

CORS_ALLOW_CREDENTIALS = True
# 🔴 `idempotency-key` is not optional, and leaving it out breaks the whole
# collaboration (Shiksha Remote) browser plane in every deployed environment.
#
# Every unsafe route there requires an `Idempotency-Key` header
# (api-contracts.md; `collaboration/auth.py::idempotency_guard`), and the app
# is served from a DIFFERENT origin than this API everywhere it is deployed —
# www/app/teacher.shikshacom.com against api.shikshacom.com. A cross-origin
# request carrying a non-safelisted header is preflighted, and the browser
# refuses to send it at all unless that header is named here. The call then
# fails as a CORS error with no request reaching Django, so there is nothing
# in the server log to find.
#
# Nothing caught this until RC-018 drove the real app in a real browser: the
# e2e harness uses `requests`, which does not preflight, and same-origin dev
# setups do not either. `x-csrftoken` is already in `default_headers`.
CORS_ALLOW_HEADERS = list(default_headers) + ["authorization", "idempotency-key"]
# The browser reads each uploaded part's ETag back to complete a durable
# transfer (RC-019); without this a cross-origin response hides the header.
CORS_EXPOSE_HEADERS = ["etag"]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "ERROR"},
}

# --- Email (Resend HTTPS API) ---
# Uses port 443, so it works on hosts where outbound SMTP is blocked.
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "Shiksha <onboarding@resend.dev>")

# Where public /contact enquiries are emailed. The submission is stored in
# content.ContactMessage first and this notification is best-effort, so an
# unset or wrong value here delays an enquiry — it never loses one.
CONTACT_FORM_RECIPIENT = os.getenv("CONTACT_FORM_RECIPIENT", "info@shikshacom.com")

# Quiz builder's "Generate with AI" action (quizzes/views.py
# TeacherGenerateAIQuestionsView). Unset by default — the endpoint raises a
# clear RuntimeError until an operator adds a real key to the environment.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# Scholarship eligibility dedup (scholarship/services.py compute_dedup_hash).
# A server-side pepper mixed into the hash of {guardian verification
# reference, child name, child DOB} so the stored hash isn't a bare,
# realistically-reversible digest of low-entropy identity data. Falls back to
# SECRET_KEY so this works out of the box in dev/tests; production should set
# a dedicated value so rotating SECRET_KEY doesn't also reshuffle every
# existing eligibility record's hash.
SCHOLARSHIP_DEDUP_PEPPER = os.getenv("SCHOLARSHIP_DEDUP_PEPPER", "") or SECRET_KEY

# ── Push notifications (FCM) ────────────────────────────────────────────────
#
# Path to the Firebase service-account JSON. It is a REAL SECRET — it grants
# full access to the Firebase project — so it is a path to a file deployed out
# of band, never the JSON itself in an env var or this repo.
#
# 🔴 INITIALISATION MUST NOT BE ABLE TO KILL THE PROCESS. Settings run on
# every management command, every worker and every test. Calling
# `initialize_app()` unguarded means one missing or malformed file takes the
# WHOLE SITE down — not just push — and the symptom is Django failing to boot,
# which reads as a deploy failure rather than a credential problem. So this
# stays best-effort and leaves FIREBASE_APP as None, exactly matching
# notifications/push.py, which already no-ops when it cannot send.
#
# Consequence to design around, not around which to design: with no
# credential, device tokens still REGISTER and store (fcm_django is installed
# unconditionally) and sends silently do nothing. That is the intended
# ordering — tokens accumulate, and the day the key lands they all work.
FIREBASE_SERVICE_ACCOUNT_JSON = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "")
FIREBASE_APP = None
if FIREBASE_SERVICE_ACCOUNT_JSON:
    try:
        import firebase_admin
        from firebase_admin import credentials as _fb_credentials

        FIREBASE_APP = firebase_admin.initialize_app(
            _fb_credentials.Certificate(FIREBASE_SERVICE_ACCOUNT_JSON)
        )
    except Exception as exc:  # noqa: BLE001 — never block boot on push
        # Imported here, not at module scope: the only other `warnings` use in
        # this file is also a local import inside a conditional, so relying on
        # it would NameError whenever that branch did not run.
        import warnings

        warnings.warn(
            "FIREBASE_SERVICE_ACCOUNT_JSON is set but Firebase could not be "
            f"initialised ({exc.__class__.__name__}: {exc}). Push will be a "
            "no-op; everything else is unaffected. Check the path and that "
            "the file is the service-account JSON from Firebase console → "
            "Project settings → Service accounts.",
            RuntimeWarning,
        )

FCM_DJANGO_SETTINGS = {
    "DEFAULT_FIREBASE_APP": FIREBASE_APP,
    "APP_VERBOSE_NAME": "Shikshacom",
    # Phones AND tablets, and a shared device can carry several profiles —
    # one-device-per-user would silently deactivate a learner's token every
    # time a sibling signed in on the same phone.
    "ONE_DEVICE_PER_USER": False,
    # FCM reports permanently dead tokens; pruning them keeps send batches
    # small and stops a reinstalled app accumulating ghost rows forever.
    "DELETE_INACTIVE_DEVICES": True,
    "UPDATE_ON_DUPLICATE_REG_ID": True,
}

LIVEKIT_URL = os.getenv("LIVEKIT_URL")
# Counsellor <-> learner messaging (counseling/messaging.py). Off until an
# operator sets it; an env flag because global_settings migration numbers
# are contested across branches.
COUNSELLING_MESSAGING_ENABLED = os.getenv("COUNSELLING_MESSAGING_ENABLED", "").lower() in ("1", "true", "yes")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET")
BUNNY_LIBRARY_ID = os.getenv("BUNNY_LIBRARY_ID")
BUNNY_API_KEY = os.getenv("BUNNY_API_KEY")
BUNNY_CDN_HOST = os.getenv("BUNNY_CDN_HOST", "")
BUNNY_STREAM_URL = os.getenv("BUNNY_STREAM_URL", "https://video.bunnycdn.com")
BUNNY_EMBED = os.getenv("BUNNY_EMBED", "https://iframe.mediadelivery.net/embed")
# Bunny Stream "Embed View Token Authentication" key — a THIRD Bunny secret,
# distinct from BUNNY_API_KEY (uploads) and BUNNY_STORAGE_API_KEY (files).
# Found in the Stream dashboard under Library → Security → Embed View Token
# Authentication. config/bunny_signing.py uses it to sign short-lived iframe
# playback URLs so a copied embed link stops working; without it every
# recording URL is permanent and unauthenticated (see that module's docstring).
# Signing alone is not enforcement: the same library setting must also be
# switched ON in Bunny, or unsigned URLs keep working.
BUNNY_STREAM_TOKEN_KEY = os.getenv("BUNNY_STREAM_TOKEN_KEY", "")

# Razorpay — referenced by payments/services.py (order creation, at module
# import time) and payments/webhooks.py (signature verification) but never
# actually defined here before now; both would raise AttributeError the
# moment either code path ran. Dormant while GlobalSettings.payment_mode
# is "free"/"manual_upi", but must exist so switching to "razorpay" doesn't
# immediately break checkout and payment confirmation.
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")

ASGI_APPLICATION = "config.asgi.application"
# ── Redis DB layout (M0 — Phase 3 §25/§32) ─────────────
# Previously channels used the implicit default db (0) and Celery used db 1,
# with no dedicated space for anything else. Made explicit here + a third db
# reserved for platform use (chat unread counters, rate limiting; presence
# later) so a maintenance flush of one concern can never touch another.
REDIS_CHANNELS_URL = os.getenv("REDIS_CHANNELS_URL", "redis://127.0.0.1:6379/0")
REDIS_PLATFORM_URL = os.getenv("REDIS_PLATFORM_URL", "redis://127.0.0.1:6379/2")
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": [REDIS_CHANNELS_URL]},
    },
}
# Default cache on the platform Redis db. DRF throttling uses this cache, so
# rate limits are now shared across uvicorn workers instead of per-process
# LocMem counters that reset on every restart. KEY_PREFIX keeps Django's
# cache keys out of the way of the raw platform keys (chat unread counters)
# that share db2.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_PLATFORM_URL,
        "KEY_PREFIX": "djcache",
    },
}
GNEWS_API_KEY = os.getenv("GNEWS_API_KEY")

# ── Payments ────────────────────────────────────────
# The live payment mode is normally read from the GlobalSettings singleton
# (admin-toggleable, no restart). This env var is only the fallback used
# before that table exists / is migrated. Values: free | manual_upi | razorpay
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "free")
# ── Celery ──────────────────────────────────────────
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/1")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://127.0.0.1:6379/1")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "Asia/Kolkata"
CELERY_TASK_ALWAYS_EAGER = False

# ── Notifications: SMS / reminders (see notifications/policy.py) ──────────
# Provider: console (dev, logs only) | msg91 (production, DLT-native)
#           | twilio (international fallback)
SMS_PROVIDER = os.getenv("SMS_PROVIDER", "console")
SMS_DEFAULT_COUNTRY_CODE = "+91"

MSG91_AUTH_KEY = os.getenv("MSG91_AUTH_KEY", "")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM = os.getenv("TWILIO_FROM", "")

# Every "text" below must MATCH ITS DLT-REGISTERED TEMPLATE 1:1 with
# {#var#} → {name}. Register on your operator's DLT portal, create the
# matching Flow on MSG91, and drop each flow id into the env. The console
# provider renders "text" directly, so dev works with zero registration.
SMS_TEMPLATES = {
    "booking_confirmed": {
        "text": "Your ShikshaCom session {title} is confirmed for {when}. See app for details. -SHIKSHACOM",
        "msg91_flow_id": os.getenv("MSG91_FLOW_BOOKING_CONFIRMED", ""),
    },
    "booking_cancelled": {
        "text": "Your ShikshaCom session {title} on {when} was cancelled. Open the app to rebook. -SHIKSHACOM",
        "msg91_flow_id": os.getenv("MSG91_FLOW_BOOKING_CANCELLED", ""),
    },
    "booking_rescheduled": {
        "text": "Your ShikshaCom session {title} was rescheduled to {when}. Confirm in the app. -SHIKSHACOM",
        "msg91_flow_id": os.getenv("MSG91_FLOW_BOOKING_RESCHEDULED", ""),
    },
    "session_reminder": {
        "text": "Reminder: {title} starts at {when}. Join from the ShikshaCom app. -SHIKSHACOM",
        "msg91_flow_id": os.getenv("MSG91_FLOW_SESSION_REMINDER", ""),
    },
    "payment_receipt": {
        "text": "ShikshaCom: payment of Rs.{amount} received. Ref {ref}. Receipt emailed. -SHIKSHACOM",
        "msg91_flow_id": os.getenv("MSG91_FLOW_PAYMENT_RECEIPT", ""),
    },
    "enrollment_approved": {
        "text": "Your ShikshaCom enrollment for {course} is approved. Start learning in the app. -SHIKSHACOM",
        "msg91_flow_id": os.getenv("MSG91_FLOW_ENROLLMENT_APPROVED", ""),
    },
}

# Reminder sweep: offsets (minutes before start) and how often beat runs
# it. Offsets ≥180 min are treated as the "24h" tier (email+push);
# smaller ones as the "1h" tier (SMS+push) — see notifications/tasks.py.
NOTIFY_REMINDER_OFFSETS_MIN = [1440, 60]
NOTIFY_REMINDER_SWEEP_MINUTES = 5

CELERY_BEAT_SCHEDULE = globals().get("CELERY_BEAT_SCHEDULE", {})
CELERY_BEAT_SCHEDULE["notifications-session-reminders"] = {
    "task": "notifications.send_session_reminders",
    "schedule": NOTIFY_REMINDER_SWEEP_MINUTES * 60,
}
CELERY_BEAT_SCHEDULE["counseling-expire-stale-requests"] = {
    "task": "counseling.expire_stale_requests",
    "schedule": NOTIFY_REMINDER_SWEEP_MINUTES * 60,
}

# Private unpublished manuscripts: persistent local volume, outside MEDIA_ROOT/CDN.
RESEARCH_PRIVATE_ROOT = os.getenv("RESEARCH_PRIVATE_ROOT", str(BASE_DIR / "private_research"))
RESEARCH_PUBLIC_URL = os.getenv("RESEARCH_PUBLIC_URL", "https://shikshacom.com")
RESEARCH_ADMIN_URL = os.getenv("RESEARCH_ADMIN_URL", "https://admin.shikshacom.com")

# ── Shiksha Remote durable private transfers (RC-019) ──────────────────────
# Quarantine storage for large private files. Owner decision 2026-12-09: both
# backends exist; the OWNER CHOSE "local" on 2026-12-09 (free, no new account;
# Bunny's S3 API is closed-preview and sends no ETag). Empty = refused.
#   "local" — a private directory on this box, NEVER under MEDIA_ROOT (a
#             system check refuses that). Parts are PUT through Django; the
#             download goes out through nginx's internal /internal-transfers/
#             location (nginx/default.conf) when MEDIA_SERVED_BY_NGINX.
#   "s3"    — a PRIVATE S3-compatible bucket (DigitalOcean Spaces). The browser
#             PUTs each part straight to a 5-minute presigned URL; downloads
#             are a 60-second presigned GET. 🔴 Never point this at the Bunny
#             `shiksha` zone: it is shared by dev and prod and sits behind a
#             public CDN.
# Defaulting to "local" switches NOTHING on: durable offers still need
# COLLAB_CLAMD_ADDRESS and collaboration_durable_transfers_enabled.
COLLAB_DURABLE_STORAGE = os.getenv("COLLAB_DURABLE_STORAGE", "local")
COLLAB_DURABLE_ROOT = os.getenv("COLLAB_DURABLE_ROOT", str(BASE_DIR / "private_transfers"))
COLLAB_DURABLE_S3_BUCKET = os.getenv("COLLAB_DURABLE_S3_BUCKET", "")
COLLAB_DURABLE_S3_ENDPOINT_URL = os.getenv("COLLAB_DURABLE_S3_ENDPOINT_URL", "")
COLLAB_DURABLE_S3_REGION = os.getenv("COLLAB_DURABLE_S3_REGION", "")
COLLAB_DURABLE_S3_ACCESS_KEY_ID = os.getenv("COLLAB_DURABLE_S3_ACCESS_KEY_ID", "")
COLLAB_DURABLE_S3_SECRET_ACCESS_KEY = os.getenv("COLLAB_DURABLE_S3_SECRET_ACCESS_KEY", "")
COLLAB_DURABLE_S3_PREFIX = os.getenv("COLLAB_DURABLE_S3_PREFIX", "quarantine/")
# The malware scanner: a clamd address, "unix:///run/clamav/clamd.ctl" or
# "tcp://10.0.0.5:3310". Empty = no scanner = durable transfers refused, and
# anything already uploaded stays quarantined (fail closed). clamd.conf needs
# StreamMaxLength >= durable_transfer_max_bytes, AlertExceedsMax yes and
# AlertEncrypted yes — see docs/architecture/shiksha-remote/evidence/rc019-*.md.
COLLAB_CLAMD_ADDRESS = os.getenv("COLLAB_CLAMD_ADDRESS", "")
COLLAB_CLAMD_TIMEOUT_SECONDS = int(os.getenv("COLLAB_CLAMD_TIMEOUT_SECONDS", "120"))
CELERY_BEAT_SCHEDULE["collaboration-durable-transfer-sweep"] = {
    "task": "sessions_app.sweep_durable_transfers", "schedule": 300,
}

# Research Hub v2; legacy submissions retain their stored v1 requirements.
RESEARCH_DEFAULT_REVIEWS = 2
RESEARCH_AUTO_MATCHING = True
RESEARCH_INVITATION_HOURS = 48
RESEARCH_REVIEW_DAYS = 7
RESEARCH_REVIEWER_CAPACITY = 3
CELERY_BEAT_SCHEDULE["research-review-deadlines"] = {
    "task": "documents.sweep_research_reviews", "schedule": 300,
}
