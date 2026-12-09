"""Quarantine verification for durable private transfers (RC-019).

``file-transfer-architecture.md`` §Durable transfer: "Celery scans quarantine
objects with pinned/updated malware engine, resource/time limits, archive
depth/expanded-size limits, encrypted archive policy=reject. Scanner
error/unavailable remains quarantined; no fail-open download. Only verified
clean object transitions to ready."

One pass over the stored bytes does all three checks at once, so a 100 MiB
object is read exactly once:

* **length** — counted, and the read aborts the moment it passes the declared
  size;
* **SHA-256** — computed here from the bytes, compared with the offer. Never
  the sender's word, never an ETag;
* **malware** — the same chunks are streamed to clamd over its ``INSTREAM``
  protocol (spoken directly; it is four lines of framing and needs no new
  dependency).

Owner decision 2026-12-09: the scanner is **pluggable and no host exists
yet**. ``COLLAB_CLAMD_ADDRESS`` unset means ``get_scanner()`` is None: no
durable offer is accepted, and anything already uploaded stays quarantined.

🔴 **Archive limits and encrypted-archive rejection are clamd's job, and need
its config.** clamd reports a limit it hit (``AlertExceedsMax yes``) or an
encrypted archive (``AlertEncrypted yes``) as ``… FOUND``, which this module
treats exactly like malware: never ready. ``StreamMaxLength`` must be at
least ``durable_transfer_max_bytes`` or clamd answers ``INSTREAM size limit
exceeded. ERROR`` — a *refusal*, which fails the transfer closed rather than
calling it clean. Our side never unpacks anything.
"""
import hashlib
import logging
import socket
import struct
import time
from collections import namedtuple
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

SCAN_LOCK_SECONDS = 20 * 60
_FRAME = 256 * 1024          # INSTREAM chunk; well under clamd's StreamMaxLength
_REPLY_MAX = 4096
_HEAD_BYTES = 4096

Verdict = namedtuple("Verdict", ["clean", "signature"])


class ScannerUnavailable(Exception):
    """Could not reach clamd, or it did not answer in time. Retry later."""


class ScannerRefused(Exception):
    """clamd answered with an ERROR (a size limit, a config fault). Retrying
    the same bytes will not help, and this is never treated as clean."""


class ClamdScanner:
    def __init__(self, address, timeout=120):
        parsed = urlparse(address)
        if parsed.scheme == "unix" and parsed.path:
            self.family, self.target = socket.AF_UNIX, parsed.path
        elif parsed.scheme == "tcp" and parsed.hostname and parsed.port:
            self.family, self.target = socket.AF_INET, (parsed.hostname, parsed.port)
        else:
            raise ValueError("COLLAB_CLAMD_ADDRESS must be unix:///path or tcp://host:port")
        self.timeout = timeout

    def _connect(self):
        sock = socket.socket(self.family, socket.SOCK_STREAM)
        sock.settimeout(min(self.timeout, 30))
        try:
            sock.connect(self.target)
        except OSError as exc:
            sock.close()
            raise ScannerUnavailable(f"connect: {exc.__class__.__name__}") from exc
        return sock

    @staticmethod
    def _read_reply(sock):
        data = b""
        while b"\0" not in data and len(data) < _REPLY_MAX:
            piece = sock.recv(1024)
            if not piece:
                break
            data += piece
        return data.split(b"\0", 1)[0].decode("utf-8", "replace").strip()

    def ping(self):
        sock = self._connect()
        try:
            sock.sendall(b"zPING\0")
            return self._read_reply(sock) == "PONG"
        except OSError as exc:
            raise ScannerUnavailable(f"ping: {exc.__class__.__name__}") from exc
        finally:
            sock.close()

    def scan(self, chunks):
        """Stream ``chunks`` to clamd; return a Verdict or raise."""
        deadline = time.monotonic() + self.timeout
        sock = self._connect()
        try:
            try:
                sock.sendall(b"zINSTREAM\0")
                for chunk in chunks:
                    for start in range(0, len(chunk), _FRAME):
                        if time.monotonic() > deadline:
                            raise ScannerUnavailable("scan exceeded its time limit")
                        piece = chunk[start:start + _FRAME]
                        sock.sendall(struct.pack("!L", len(piece)) + piece)
                sock.sendall(struct.pack("!L", 0))
            except (BrokenPipeError, ConnectionResetError):
                # clamd hangs up mid-stream when it hits StreamMaxLength; its
                # reason is usually still waiting to be read.
                pass
            sock.settimeout(max(1.0, deadline - time.monotonic()))
            reply = self._read_reply(sock)
        except socket.timeout as exc:
            raise ScannerUnavailable("clamd did not answer in time") from exc
        except OSError as exc:
            raise ScannerUnavailable(f"scan: {exc.__class__.__name__}") from exc
        finally:
            sock.close()
        return self.parse(reply)

    @staticmethod
    def parse(reply):
        if not reply:
            raise ScannerUnavailable("clamd closed the connection without a verdict")
        body = reply.split(":", 1)[1].strip() if reply.startswith("stream:") else reply
        if body == "OK":
            return Verdict(True, "")
        if body.endswith(" FOUND"):
            return Verdict(False, body[:-len(" FOUND")].strip()[:128] or "unknown")
        if body.endswith("ERROR"):
            raise ScannerRefused(body[:128])
        raise ScannerUnavailable(f"unrecognised clamd reply: {body[:64]!r}")


def get_scanner():
    address = getattr(settings, "COLLAB_CLAMD_ADDRESS", "")
    if not address:
        return None
    return ClamdScanner(address, timeout=getattr(settings, "COLLAB_CLAMD_TIMEOUT_SECONDS", 120))


# ── Server-side type detection ────────────────────────────────────────────

_MAGIC = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"PK\x03\x04", "application/zip"),
    (b"MZ", "application/vnd.microsoft.portable-executable"),
    (b"\x7fELF", "application/x-executable"),
    (b"\xca\xfe\xba\xbe", "application/x-mach-binary"),
    (b"\xcf\xfa\xed\xfe", "application/x-mach-binary"),
    (b"#!", "text/x-script"),
)


def sniff_mime(head):
    """What the first bytes say the file is. Used to label the download and
    never to trust it: a download is always an attachment with nosniff, and
    only a short allowlist of types is ever echoed as Content-Type."""
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    for magic, mime in _MAGIC:
        if head.startswith(magic):
            return mime
    lowered = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if lowered.startswith(b"<"):
        if b"<svg" in lowered:
            return "image/svg+xml"
        if b"<html" in lowered or b"<!doctype html" in lowered or b"<script" in lowered:
            return "text/html"
        return "application/xml"
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError:
        # A multi-byte character cut at the head boundary is still text.
        try:
            text = head[:-3].decode("utf-8")
        except UnicodeDecodeError:
            return "application/octet-stream"
    if all(c.isprintable() or c in "\r\n\t\f" for c in text):
        return "text/plain"
    return "application/octet-stream"


# ── The pipeline ──────────────────────────────────────────────────────────


class _Excess(Exception):
    pass


def process(transfer_id):
    """Verify and scan one ``scanning`` transfer; record the verdict.

    Safe to call repeatedly and concurrently: a cache lock keeps one run per
    transfer, and ``record_scan`` ignores a transfer that is no longer
    scanning. Returns the outcome it recorded, for logs and tests.
    """
    from sessions_app.models import FileTransfer

    from . import storage
    from . import transfers as svc

    t = FileTransfer.objects.filter(id=transfer_id).first()
    if t is None or t.state != svc.SCANNING:
        return "skipped"
    lock = f"collab:xfer:scan:{t.id}"
    if not cache.add(lock, 1, timeout=SCAN_LOCK_SECONDS):
        return "busy"
    try:
        scanner = get_scanner()
        if scanner is None:
            svc.record_scan(t.id, outcome="error", detail="scanner_not_configured")
            return "error"
        backend = storage.get_storage(t.storage_backend)
        if backend is None:
            svc.record_scan(t.id, outcome="error", detail="storage_not_configured")
            return "error"

        hasher = hashlib.sha256()
        seen = {"bytes": 0, "head": b""}

        def tee():
            for chunk in backend.iter_chunks(t.storage_key):
                seen["bytes"] += len(chunk)
                if seen["bytes"] > t.size_bytes:
                    raise _Excess()
                if len(seen["head"]) < _HEAD_BYTES:
                    seen["head"] += chunk[:_HEAD_BYTES - len(seen["head"])]
                hasher.update(chunk)
                yield chunk

        try:
            verdict = scanner.scan(tee())
        except _Excess:
            outcome, detail = "size_mismatch", ""
        except storage.StorageError as exc:
            outcome, detail = "missing", exc.code
        except ScannerRefused as exc:
            outcome, detail = "refused", str(exc)
        except (ScannerUnavailable, storage.StorageUnavailable) as exc:
            logger.warning("durable scan of %s deferred: %s", t.id, exc)
            outcome, detail = "error", str(exc)
        except Exception as exc:  # noqa: BLE001 — incl. Celery's SoftTimeLimitExceeded
            # Anything unexpected still counts an attempt, so a file that
            # always breaks the scan reaches MAX_SCAN_ATTEMPTS and fails
            # closed instead of being retried forever.
            logger.exception("durable scan of %s failed unexpectedly", t.id)
            outcome, detail = "error", exc.__class__.__name__
        else:
            if not verdict.clean:
                outcome, detail = "infected", verdict.signature
            elif seen["bytes"] != t.size_bytes:
                outcome, detail = "size_mismatch", ""
            elif hasher.hexdigest() != t.sha256:
                outcome, detail = "hash_mismatch", ""
            else:
                outcome, detail = "clean", ""
        svc.record_scan(t.id, outcome=outcome, detail=detail,
                        detected_mime=sniff_mime(seen["head"]) if outcome == "clean" else "")
        if outcome == "infected":
            # Metadata only: the signature name, never the file name.
            logger.warning("durable transfer %s quarantined: %s", t.id, detail)
        return outcome
    finally:
        cache.delete(lock)
