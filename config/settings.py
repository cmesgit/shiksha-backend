"""Settings dispatcher.

Reads DJANGO_ENV from the environment and loads the matching settings module.
Defaults to production. Set DJANGO_ENV=dev on the dev droplet's .env file.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env BEFORE checking DJANGO_ENV below. settings_base.py also calls
# load_dotenv() further down this import chain, but by then this file has
# already picked a branch — if DJANGO_ENV only lives in .env (not a real
# exported shell/systemd env var), that check always saw None and always
# fell through to settings_prod, no matter what .env said.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

if os.getenv("DJANGO_ENV") == "dev":
    from .settings_dev import *  # noqa: F401,F403

    # The dev server is on the internet and this repo is public, so the
    # fallback key in settings_base is known to everyone. With it, anyone can
    # sign a login token for any dev account. Dev ran like this until
    # 2026-12-10. settings_prod has the same check; it lives here rather than
    # in settings_dev because the test settings import settings_dev and run
    # without a key.
    if SECRET_KEY == "django-insecure-fallback":  # noqa: F405
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured(
            "SECRET_KEY is not set in .env — refusing to start the dev server "
            "with the public fallback key."
        )
else:
    from .settings_prod import *  # noqa: F401,F403
