"""Quarantine storage for durable private transfers (RC-019).

Spec: ``file-transfer-architecture.md`` §Durable transfer and
``api-contracts.md`` §File transfer APIs (upload-parts / upload-complete /
download). Owner decision 2026-12-09: **both backends exist** and the
deployment picks one with ``COLLAB_DURABLE_STORAGE``:

``local``  A private directory (``COLLAB_DURABLE_ROOT``) on the app box. The
           part URLs point back at this API (``PUT transfers/{id}/parts/{n}/``)
           carrying a 5-minute signed token, so bytes pass through Django.
           Downloads leave through nginx's ``internal`` location
           ``/internal-transfers/`` when ``MEDIA_SERVED_BY_NGINX``.
``s3``     A **private** S3-compatible bucket (DigitalOcean Spaces). The part
           URLs are presigned ``UploadPart`` PUTs (5 minutes), so no file byte
           crosses the app box on the way in; a download is a 60-second
           presigned GET — the residual capability window the contract
           discloses.

Rules that are easy to lose:

🔴 **Object keys are random** (``new_key``), never a user name, a file name or
the transfer id. A key in a log or a URL says nothing about whose file it is.

🔴 **An ETag is not a digest.** The client's ETags are used only to tell the
backend which parts to stitch together; the real check is the size of every
part (``expected_part_size``) here, and the SHA-256 of the assembled object,
which ``scanning`` computes server-side from the bytes themselves.

🔴 **Excess bytes abort.** A part larger than its slot, or a part number past
the end, is refused — never truncated, never stitched.

🔴 **Nothing here decides who may do what.** Every caller in ``transfers`` has
already checked the transfer's state, party and deadlines; this module moves
bytes and nothing else, which is why it never sees a request user.
"""
import hashlib
import logging
import math
import os
import re
import secrets
import shutil
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.core import checks, signing
from django.http import FileResponse, HttpResponse, HttpResponseRedirect

logger = logging.getLogger(__name__)

#: ``api-contracts.md``: "part_size_bytes:8388608". Every part but the last is
#: exactly this long; the last carries the remainder.
PART_SIZE = 8 * 1024 * 1024
PART_URL_TTL_SECONDS = 300         # "Multipart part URLs … expire 5min"
DOWNLOAD_URL_TTL_SECONDS = 60      # "signed URL lifetime ≤ 60s"
MAX_PARTS_PER_REQUEST = 20         # "max20 URLs/request"
ORPHAN_GRACE = timedelta(hours=24)
CHUNK = 1024 * 1024
_KEY = re.compile(r"^[0-9a-f]{64}$")
_TOKEN_SALT = "shiksha.collab.durable.part.v1"

#: Types a download may be labelled with. Everything else — HTML, SVG, XML,
#: scripts, anything unknown — goes out as application/octet-stream, and every
#: download is an attachment with nosniff regardless.
SAFE_CONTENT_TYPES = frozenset({
    "application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp",
    "text/plain", "application/zip",
})


class StorageError(Exception):
    """The bytes are wrong (missing part, wrong size, excess, bad ETag)."""

    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


class StorageUnavailable(Exception):
    """The backend could not be reached or refused for its own reasons."""


# ── Arithmetic shared by both backends ────────────────────────────────────


def part_count(size_bytes):
    return max(1, math.ceil(size_bytes / PART_SIZE))


def expected_part_size(size_bytes, number):
    total = part_count(size_bytes)
    if number < 1 or number > total:
        return None
    if number < total:
        return PART_SIZE
    return size_bytes - PART_SIZE * (total - 1)


def new_key():
    return secrets.token_hex(32)


def _check_key(key):
    if not isinstance(key, str) or not _KEY.match(key):
        # Only ever reached by a bug: keys are minted here, never parsed from
        # a request. Refuse rather than build a path or object name from it.
        raise StorageError("invalid_key", "Malformed storage key.")
    return key


def validate_parts(size_bytes, parts):
    """The client's ``[{number, etag}]`` list: exactly 1..N, once each."""
    total = part_count(size_bytes)
    if not isinstance(parts, list) or not parts:
        raise StorageError("invalid_parts", "parts must be a non-empty list.")
    seen = {}
    for item in parts:
        if not isinstance(item, dict) or set(item) != {"number", "etag"}:
            raise StorageError("invalid_parts", "Each part is {number, etag}.")
        number, etag = item["number"], item["etag"]
        if isinstance(number, bool) or not isinstance(number, int):
            raise StorageError("invalid_parts", "A part number must be an integer.")
        if not isinstance(etag, str) or not etag.strip() or len(etag) > 200:
            raise StorageError("invalid_parts", "A part etag must be a short string.")
        if number in seen:
            raise StorageError("invalid_parts", "A part number appears twice.")
        if number < 1 or number > total:
            raise StorageError("too_large", "There are more parts than the file's size allows.")
        seen[number] = etag.strip().strip('"')
    if len(seen) != total:
        raise StorageError("parts_incomplete", "Not every part has been uploaded yet.")
    return seen


# ── Response helpers ──────────────────────────────────────────────────────


def safe_content_type(detected):
    return detected if detected in SAFE_CONTENT_TYPES else "application/octet-stream"


def content_disposition(name):
    """Always ``attachment`` — a durable file never renders in the browser."""
    fallback = "".join(c for c in name if 32 <= ord(c) < 127 and c not in '"\\') or "file"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def harden(response):
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "no-store"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response["Referrer-Policy"] = "no-referrer"
    response["Cross-Origin-Resource-Policy"] = "same-site"
    return response


# ── Part tokens (local backend) ───────────────────────────────────────────


def _upload_fingerprint(upload_id):
    return hashlib.sha256(upload_id.encode()).hexdigest()[:24]


def sign_part(transfer_id, upload_id, number):
    return signing.dumps(
        {"t": str(transfer_id), "u": _upload_fingerprint(upload_id), "n": int(number)},
        salt=_TOKEN_SALT, compress=False,
    )


def verify_part(token, transfer_id, upload_id, number):
    """True only for a live token minted for exactly this transfer, upload
    attempt and part number. A token for part 2 cannot write part 3."""
    if not isinstance(token, str) or not token or len(token) > 400:
        return False
    try:
        data = signing.loads(token, salt=_TOKEN_SALT, max_age=PART_URL_TTL_SECONDS)
    except signing.BadSignature:  # includes SignatureExpired
        return False
    return (isinstance(data, dict)
            and data.get("t") == str(transfer_id)
            and data.get("u") == _upload_fingerprint(upload_id)
            and data.get("n") == int(number))


# ── Local disk ────────────────────────────────────────────────────────────


class LocalStorage:
    name = "local"

    def __init__(self, root=None):
        self.root = os.path.realpath(root or settings.COLLAB_DURABLE_ROOT)

    def _dir(self, key):
        _check_key(key)
        return os.path.join(self.root, key[:2], key)

    def _object(self, key):
        return os.path.join(self._dir(key), "object")

    def create_upload(self, key, size_bytes):
        try:
            # makedirs applies ``mode`` to the leaf only; the root itself must
            # be 700 too, or every quarantined file name is listable by any
            # local user.
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            fan_out = os.path.join(self.root, key[:2])
            if not os.path.isdir(fan_out):
                os.makedirs(fan_out, mode=0o700, exist_ok=True)
            os.mkdir(self._dir(key), 0o700)          # exists already = refuse, as before
            os.mkdir(os.path.join(self._dir(key), "parts"), 0o700)
        except OSError as exc:
            raise StorageUnavailable(f"cannot create upload directory: {exc.__class__.__name__}")
        return secrets.token_urlsafe(24)

    def part_urls(self, t, numbers, *, api_base):
        base = api_base.rstrip("/")
        return {n: (f"{base}/api/sessions/collaboration/v1/transfers/{t.id}/parts/{n}/"
                    f"?token={quote(sign_part(t.id, t.upload_id, n), safe='')}")
                for n in numbers}

    def put_part(self, key, size_bytes, number, read):
        """Write part ``number`` from ``read(n) -> bytes``; return its ETag.

        Reads at most one byte past the slot, so an oversized body is refused
        without ever being stored or read in full. Atomic: a part is either
        the complete new part or whatever was there before.
        """
        expected = expected_part_size(size_bytes, number)
        if expected is None:
            raise StorageError("too_large", "There is no such part for a file this size.")
        parts = os.path.join(self._dir(key), "parts")
        if not os.path.isdir(parts):
            raise StorageError("upload_closed", "This upload is no longer open.")
        md5 = hashlib.md5(usedforsecurity=False)
        tmp = os.path.join(parts, f".{number}.{secrets.token_hex(4)}.tmp")
        written = 0
        try:
            with open(tmp, "wb") as fh:
                while written <= expected:
                    chunk = read(min(CHUNK, expected + 1 - written))
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > expected:
                        break
                    md5.update(chunk)
                    fh.write(chunk)
            if written > expected:
                raise StorageError("too_large", "This part is larger than its slot.")
            if written != expected:
                raise StorageError("part_size_mismatch",
                                   f"Part {number} must be exactly {expected} bytes.")
            etag = md5.hexdigest()
            os.replace(tmp, os.path.join(parts, str(number)))
            with open(os.path.join(parts, f"{number}.etag"), "w") as fh:
                fh.write(etag)
            return etag
        except OSError as exc:
            raise StorageUnavailable(f"cannot write part: {exc.__class__.__name__}")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def complete(self, key, upload_id, size_bytes, parts):
        wanted = validate_parts(size_bytes, parts)
        part_dir = os.path.join(self._dir(key), "parts")
        if not os.path.isdir(part_dir):
            raise StorageError("upload_closed", "This upload is no longer open.")
        for number, etag in wanted.items():
            path = os.path.join(part_dir, str(number))
            if not os.path.exists(path):
                raise StorageError("parts_incomplete", f"Part {number} has not been uploaded.")
            if os.path.getsize(path) != expected_part_size(size_bytes, number):
                raise StorageError("part_size_mismatch", f"Part {number} is the wrong size.")
            with open(os.path.join(part_dir, f"{number}.etag")) as fh:
                if fh.read().strip() != etag:
                    raise StorageError("etag_mismatch",
                                       f"Part {number} is not the part that was uploaded.")
        target = self._object(key)
        tmp = target + ".tmp"
        try:
            with open(tmp, "wb") as out:
                for number in sorted(wanted):
                    with open(os.path.join(part_dir, str(number)), "rb") as fh:
                        shutil.copyfileobj(fh, out, CHUNK)
            if os.path.getsize(tmp) != size_bytes:
                raise StorageError("size_mismatch", "The assembled file is the wrong size.")
            os.replace(tmp, target)
            shutil.rmtree(part_dir)
        except OSError as exc:
            raise StorageUnavailable(f"cannot assemble: {exc.__class__.__name__}")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def size(self, key):
        try:
            return os.path.getsize(self._object(key))
        except FileNotFoundError:
            raise StorageError("missing", "The stored file is missing.")

    def iter_chunks(self, key):
        try:
            fh = open(self._object(key), "rb")
        except FileNotFoundError:
            raise StorageError("missing", "The stored file is missing.")
        with fh:
            while True:
                chunk = fh.read(CHUNK)
                if not chunk:
                    return
                yield chunk

    def delete(self, key, upload_id=""):
        path = self._dir(key)
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise StorageUnavailable(f"cannot delete: {exc.__class__.__name__}")
        try:
            os.rmdir(os.path.dirname(path))  # the two-character fan-out dir, if now empty
        except OSError:
            pass

    def download_response(self, key, name, content_type):
        path = self._object(key)
        if not os.path.exists(path):
            raise StorageError("missing", "The stored file is missing.")
        if getattr(settings, "MEDIA_SERVED_BY_NGINX", False):
            response = HttpResponse(content_type=content_type)
            response["X-Accel-Redirect"] = f"/internal-transfers/{key[:2]}/{key}/object"
        else:
            response = FileResponse(open(path, "rb"), content_type=content_type)
        response["Content-Disposition"] = content_disposition(name)
        return harden(response)

    def stored_keys(self):
        """``(key, last_modified, upload_id)`` for every object on disk."""
        root = Path(self.root)
        if not root.is_dir():
            return
        for fan in root.iterdir():
            if not fan.is_dir() or len(fan.name) != 2:
                continue
            for item in fan.iterdir():
                if item.is_dir() and _KEY.match(item.name):
                    modified = datetime.fromtimestamp(item.stat().st_mtime, tz=dt_timezone.utc)
                    yield item.name, modified, ""


# ── S3-compatible (DigitalOcean Spaces) ───────────────────────────────────


def _client_error_code(exc):
    response = getattr(exc, "response", None) or {}
    return (response.get("Error") or {}).get("Code", "")


class S3Storage:
    name = "s3"

    def __init__(self, client=None, bucket=None, prefix=None):
        self.bucket = bucket or settings.COLLAB_DURABLE_S3_BUCKET
        self.prefix = settings.COLLAB_DURABLE_S3_PREFIX if prefix is None else prefix
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import boto3  # lazily: a deployment that never picks "s3" never loads it
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=settings.COLLAB_DURABLE_S3_ENDPOINT_URL or None,
                region_name=settings.COLLAB_DURABLE_S3_REGION or None,
                aws_access_key_id=settings.COLLAB_DURABLE_S3_ACCESS_KEY_ID or None,
                aws_secret_access_key=settings.COLLAB_DURABLE_S3_SECRET_ACCESS_KEY or None,
                config=Config(signature_version="s3v4", connect_timeout=5,
                              read_timeout=30, retries={"max_attempts": 3}),
            )
        return self._client

    def _key(self, key):
        return f"{self.prefix}{_check_key(key)}"

    def _call(self, method, **kwargs):
        try:
            return getattr(self.client, method)(**kwargs)
        except StorageError:
            raise
        except Exception as exc:  # noqa: BLE001 — botocore raises a zoo of types
            raise StorageUnavailable(f"{method} failed: {_client_error_code(exc) or exc.__class__.__name__}") from exc

    def create_upload(self, key, size_bytes):
        r = self._call("create_multipart_upload", Bucket=self.bucket, Key=self._key(key),
                       ContentType="application/octet-stream")
        return r["UploadId"]

    def part_urls(self, t, numbers, *, api_base=None):
        out = {}
        for n in numbers:
            out[n] = self._call(
                "generate_presigned_url", ClientMethod="upload_part",
                Params={"Bucket": self.bucket, "Key": self._key(t.storage_key),
                        "UploadId": t.upload_id, "PartNumber": n},
                ExpiresIn=PART_URL_TTL_SECONDS, HttpMethod="PUT",
            )
        return out

    def _listed_parts(self, key, upload_id):
        listed, marker = {}, 0
        while True:
            kwargs = {"Bucket": self.bucket, "Key": self._key(key), "UploadId": upload_id,
                      "MaxParts": 1000}
            if marker:
                kwargs["PartNumberMarker"] = marker
            r = self._call("list_parts", **kwargs)
            for p in r.get("Parts", []):
                listed[int(p["PartNumber"])] = (int(p["Size"]), str(p["ETag"]).strip('"'))
            if not r.get("IsTruncated"):
                return listed
            marker = int(r.get("NextPartNumberMarker") or 0)

    def complete(self, key, upload_id, size_bytes, parts):
        wanted = validate_parts(size_bytes, parts)
        listed = self._listed_parts(key, upload_id)
        if set(listed) - set(wanted):
            raise StorageError("too_large", "More parts were uploaded than the file's size allows.")
        for number, etag in wanted.items():
            if number not in listed:
                raise StorageError("parts_incomplete", f"Part {number} has not been uploaded.")
            got_size, got_etag = listed[number]
            expected = expected_part_size(size_bytes, number)
            if got_size > expected:
                raise StorageError("too_large", f"Part {number} is larger than its slot.")
            if got_size != expected:
                raise StorageError("part_size_mismatch", f"Part {number} is the wrong size.")
            if got_etag != etag:
                raise StorageError("etag_mismatch",
                                   f"Part {number} is not the part that was uploaded.")
        self._call("complete_multipart_upload", Bucket=self.bucket, Key=self._key(key),
                   UploadId=upload_id,
                   MultipartUpload={"Parts": [{"PartNumber": n, "ETag": listed[n][1]}
                                              for n in sorted(wanted)]})
        if self.size(key) != size_bytes:
            raise StorageError("size_mismatch", "The assembled file is the wrong size.")

    def size(self, key):
        name = self._key(key)  # outside the try: a bad key is a refusal, not an outage
        try:
            r = self.client.head_object(Bucket=self.bucket, Key=name)
        except Exception as exc:  # noqa: BLE001
            if _client_error_code(exc) in ("404", "NoSuchKey", "NotFound"):
                raise StorageError("missing", "The stored file is missing.")
            raise StorageUnavailable(f"head_object failed: {exc.__class__.__name__}") from exc
        return int(r["ContentLength"])

    def iter_chunks(self, key):
        body = self._call("get_object", Bucket=self.bucket, Key=self._key(key))["Body"]
        try:
            for chunk in body.iter_chunks(CHUNK):
                if chunk:
                    yield chunk
        except Exception as exc:  # noqa: BLE001
            raise StorageUnavailable(f"read failed: {exc.__class__.__name__}") from exc
        finally:
            body.close()

    def delete(self, key, upload_id=""):
        if upload_id:
            try:
                self.client.abort_multipart_upload(Bucket=self.bucket, Key=self._key(key),
                                                   UploadId=upload_id)
            except Exception as exc:  # noqa: BLE001
                if _client_error_code(exc) not in ("NoSuchUpload", "404"):
                    raise StorageUnavailable(f"abort failed: {exc.__class__.__name__}") from exc
        # DeleteObject is idempotent: deleting a missing key succeeds.
        self._call("delete_object", Bucket=self.bucket, Key=self._key(key))

    def download_response(self, key, name, content_type):
        url = self._call(
            "generate_presigned_url", ClientMethod="get_object",
            Params={"Bucket": self.bucket, "Key": self._key(key),
                    "ResponseContentDisposition": content_disposition(name),
                    "ResponseContentType": content_type,
                    "ResponseCacheControl": "no-store"},
            ExpiresIn=DOWNLOAD_URL_TTL_SECONDS,
        )
        return harden(HttpResponseRedirect(url))

    def stored_keys(self):
        token = None
        while True:
            kwargs = {"Bucket": self.bucket, "Prefix": self.prefix}
            if token:
                kwargs["ContinuationToken"] = token
            r = self._call("list_objects_v2", **kwargs)
            for obj in r.get("Contents", []):
                key = obj["Key"][len(self.prefix):]
                if _KEY.match(key):
                    yield key, obj["LastModified"], ""
            if not r.get("IsTruncated"):
                break
            token = r.get("NextContinuationToken")
        r = self._call("list_multipart_uploads", Bucket=self.bucket, Prefix=self.prefix)
        for up in r.get("Uploads", []):
            key = up["Key"][len(self.prefix):]
            if _KEY.match(key):
                yield key, up["Initiated"], up["UploadId"]


# ── Selection ─────────────────────────────────────────────────────────────

_BACKENDS = {"local": LocalStorage, "s3": S3Storage}


def get_storage(name=None):
    """The configured backend, or None. ``name`` selects the backend a row was
    written with, so changing the setting later still cleans up old rows."""
    name = name if name is not None else settings.COLLAB_DURABLE_STORAGE
    if name == "s3" and not settings.COLLAB_DURABLE_S3_BUCKET:
        return None
    cls = _BACKENDS.get(name or "")
    return cls() if cls else None


@checks.register()
def durable_root_check(app_configs, **kwargs):
    """The local quarantine must never sit where nginx serves /media/ publicly."""
    if getattr(settings, "COLLAB_DURABLE_STORAGE", "") != "local":
        return []
    private = Path(settings.COLLAB_DURABLE_ROOT).resolve()
    media = Path(settings.MEDIA_ROOT).resolve()
    if private == media or media in private.parents or private in media.parents:
        return [checks.Error("COLLAB_DURABLE_ROOT must be outside MEDIA_ROOT.",
                             id="sessions_app.E001")]
    return []
