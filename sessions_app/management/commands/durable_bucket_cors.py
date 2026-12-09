"""Show or set the CORS rule the durable-transfer bucket needs (RC-019).

    manage.py durable_bucket_cors            # show what the bucket has, and what it needs
    manage.py durable_bucket_cors --apply    # replace the bucket's CORS with exactly that

🔴 **Why this exists.** With ``COLLAB_DURABLE_STORAGE="s3"`` the browser PUTs
each part straight to the bucket — a cross-origin request from the app's
origin. Without a CORS rule on the bucket, S3 / DigitalOcean Spaces refuse
the preflight and every large upload fails before a byte moves. And even
with PUT allowed, the browser can read the part's ``ETag`` response header
only if the rule lists it in ``ExposeHeaders``; S3 returns no body to fall
back on, so a missing ``ExposeHeaders`` fails every upload at the first part
with ``etag_unreadable``. Neither shows up in any server-side test.

The rule is the narrowest that works: only the collaboration origins
(``policy.allowed_origins()``), only ``PUT``, only the ``content-type``
request header. Downloads need nothing — they are a top-level navigation to
a presigned GET, not a cross-origin fetch.

🔴 ``--apply`` REPLACES the bucket's whole CORS configuration. The bucket is
meant to hold nothing but durable transfers (never the public Bunny zone,
never shared), so there should be nothing else to keep; the command refuses
if the current configuration contains a rule it did not write, unless
``--force``.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

MAX_AGE_SECONDS = 3000


def required_rule(origins):
    return {
        "ID": "shiksha-durable-transfers",
        "AllowedOrigins": sorted(origins),
        "AllowedMethods": ["PUT"],
        "AllowedHeaders": ["content-type"],
        "ExposeHeaders": ["ETag"],
        "MaxAgeSeconds": MAX_AGE_SECONDS,
    }


def _current_rules(client, bucket):
    try:
        return client.get_bucket_cors(Bucket=bucket).get("CORSRules", [])
    except Exception as exc:  # noqa: BLE001 — botocore error zoo
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code in ("NoSuchCORSConfiguration", "NoSuchCorsConfiguration"):
            return []
        raise CommandError(f"could not read the bucket's CORS: {code or exc}") from exc


def _satisfies(rules, needed):
    """Does some existing rule already allow exactly what the browser needs?"""
    for r in rules:
        if (set(needed["AllowedOrigins"]) <= set(r.get("AllowedOrigins", []))
                and "PUT" in r.get("AllowedMethods", [])
                and {h.lower() for h in r.get("AllowedHeaders", [])} & {"content-type", "*"}
                and "etag" in {h.lower() for h in r.get("ExposeHeaders", [])}):
            return True
    return False


class Command(BaseCommand):
    help = "Show or set the CORS rule the durable-transfer S3 bucket needs."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true",
                            help="Replace the bucket's CORS configuration with the rule.")
        parser.add_argument("--force", action="store_true",
                            help="With --apply: replace even rules this command did not write.")

    def handle(self, *args, apply=False, force=False, **opts):
        from sessions_app.collaboration import policy, storage

        if getattr(settings, "COLLAB_DURABLE_STORAGE", "") != "s3":
            raise CommandError('COLLAB_DURABLE_STORAGE is not "s3"; the local backend '
                               "serves parts from this API and needs no bucket CORS.")
        backend = storage.get_storage()
        if backend is None:
            raise CommandError("the S3 backend is not configured (see the system check).")
        origins = policy.allowed_origins()
        if not origins:
            raise CommandError("no collaboration origins are configured; a rule allowing "
                               "nobody would be pointless and one allowing '*' is refused.")
        if any(o == "*" or "*" in o for o in origins):
            raise CommandError("refusing a wildcard origin for a bucket of private files.")

        needed = required_rule(origins)
        rules = _current_rules(backend.client, backend.bucket)
        ok = _satisfies(rules, needed)
        self.stdout.write(f"bucket: {backend.bucket}")
        self.stdout.write(f"current rules: {rules or 'none'}")
        self.stdout.write(f"needed rule:   {needed}")
        self.stdout.write("status: " + ("OK — large uploads will work"
                                        if ok else "MISSING — every large upload will fail"))
        if not apply:
            return
        foreign = [r for r in rules if r.get("ID") != needed["ID"]]
        if foreign and not force:
            raise CommandError("the bucket has CORS rules this command did not write; "
                               "--apply would delete them. Re-run with --force if that is intended.")
        try:
            backend.client.put_bucket_cors(Bucket=backend.bucket,
                                           CORSConfiguration={"CORSRules": [needed]})
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"could not set the bucket's CORS: {exc}") from exc
        self.stdout.write(self.style.SUCCESS("applied."))
