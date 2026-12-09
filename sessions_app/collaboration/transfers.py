"""Private file transfer consent (RC-017).

Spec: ``file-transfer-architecture.md`` §Realtime private transfer and
``api-contracts.md`` §File transfer APIs. This module owns **every** write to a
``FileTransfer``; nothing else may set ``state``.

The server never sees a byte of the file. It decides *who may send what to
whom, when*, and records the recipient's verdict. The bytes go browser to
browser over a LiveKit byte stream that names exactly one destination
identity, which ``start`` hands out only after the recipient has accepted.

    offered ─accept→ accepted ─start→ sending ─verified receipt→ received
       └─reject→ rejected
    any non-terminal → cancelled | expired | failed

Rules that are easy to lose in a later refactor:

🔴 **Sender and recipient come from live bindings, never from the body.** The
body names two binding ids; the server reads who holds them. A body that could
name a user would let anyone push a file prompt at anyone.

🔴 **Only the recipient can say "received".** The sender reaching 100% means
"sent, waiting for verification". A receipt is accepted only if it reports the
exact declared size and SHA-256; anything else ends the transfer ``failed``.

🔴 **Terminal is terminal.** A late receipt never revives a cancelled transfer;
a retry is a new offer, a new consent and a new id.

🔴 **No realtime stream while control is live between the two people.** File
bytes and control input share LiveKit's reliable data channel, so ``start`` is
refused while a control grant involving either party is approved, active or
paused, and approving control cancels their sending transfers
(``cancel_for_control``). The design prefers that to promising a priority
separation the SDK does not provide.

**Who may send to whom — the owner's decision of 2026-12-09.** Anyone bound to
the room may offer a file to anyone else bound to it: no role rule, no course
gate, no teacher-only rule, and broadcast or recorded rooms are not excluded.
That is deliberately looser than control, whose OD-01/OD-03 rules are
unchanged. The recipient's explicit accept is the consent gate.

**Risky file types are warned about, not refused** (same decision). The design
proposed a denylist of executables and macro Office formats; the owner chose a
warning instead. ``warning_for`` classifies the *sanitized* name and the
declared MIME, and the warning travels in every ``Transfer`` the recipient
reads, so it can be shown before Accept. A SHA-256 proves the bytes are the
ones offered, never that they are safe — the UI must keep saying "not malware
scanned".

**Size stays bounded (10 MiB).** Not a policy choice: a realtime transfer is
held whole in the recipient's browser memory before it can be verified and
saved, so an unbounded size is an unbounded allocation in someone else's tab.
Larger files belong to the durable path.

**Durable transfers (RC-019)** take a different road for the bytes and the
same road for consent:

    offered ─accept→ accepted ─start→ uploading ─complete→ scanning ─clean→ ready
                                                                  ─verified receipt→ received

The sender uploads to quarantine storage (``storage``) only after the
recipient accepted; the server hashes and malware-scans the object itself
(``scanning``); only a verified-clean object becomes ``ready``, and only the
recipient, in the context they accepted from, can download it, until the
retention deadline. 🔴 **Scanner down means quarantined, never downloadable.**
A durable transfer survives either party leaving the room once it is past
upload, because that is what durable is for; an upload in progress still
fails when the *sender's* connection goes.
"""
import logging
import re
import unicodedata
import uuid
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from global_settings.models import GlobalSettings

from . import events
from .policy import PolicyError

logger = logging.getLogger(__name__)

# ── Limits (file-transfer-architecture.md §Realtime private transfer) ─────
MAX_REALTIME_BYTES = 10 * 1024 * 1024
MAX_ACTIVE_PER_USER = 2        # sending + receiving combined
MAX_ACTIVE_PER_ROOM = 5
OFFER_TTL = timedelta(seconds=60)
START_DEADLINE = timedelta(seconds=60)
SEND_TIMEOUT = timedelta(minutes=5)
OFFERS_PER_MINUTE = 5          # per sender, and separately per recipient
NAME_MAX_BYTES = 255
RAW_NAME_MAX_CHARS = 1024
MIME_MAX_CHARS = 120

TOPIC = "shiksha.file.bytes.v1"

# Durable (file-transfer-architecture.md §Durable transfer).
UPLOAD_TTL = timedelta(hours=1)    # "with a one-hour upload deadline"
MAX_SCAN_ATTEMPTS = 12             # ~1h of 5-minute sweeps, then fail closed

# ── States ────────────────────────────────────────────────────────────────
OFFERED = "offered"
ACCEPTED = "accepted"
REJECTED = "rejected"
SENDING = "sending"
RECEIVED = "received"
FAILED = "failed"
CANCELLED = "cancelled"
EXPIRED = "expired"
UPLOADING = "uploading"
SCANNING = "scanning"
READY = "ready"

NONTERMINAL = frozenset({OFFERED, ACCEPTED, SENDING, UPLOADING, SCANNING, READY})
TERMINAL = frozenset({REJECTED, RECEIVED, FAILED, CANCELLED, EXPIRED})

#: ``to_state -> {from_state}``. No terminal state appears on the right.
TRANSITIONS = {
    ACCEPTED: frozenset({OFFERED}),
    REJECTED: frozenset({OFFERED}),
    SENDING: frozenset({ACCEPTED}),
    UPLOADING: frozenset({ACCEPTED}),
    SCANNING: frozenset({UPLOADING}),
    READY: frozenset({SCANNING}),
    RECEIVED: frozenset({SENDING, READY}),
    FAILED: NONTERMINAL,
    CANCELLED: NONTERMINAL,
    EXPIRED: NONTERMINAL,
}

CANCEL_REASONS = frozenset({"user_cancel", "disconnected", "timeout", "error"})
RECEIPT_FAILURE_REASONS = frozenset({
    "size_mismatch", "hash_mismatch", "aborted", "too_large", "error",
})

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MIME = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,62}/[a-z0-9][a-z0-9!#$&^_.+-]{0,62}$")


class TransferError(PolicyError):
    """A refusal that already knows its contract code and HTTP status."""


# ── Feature gate ──────────────────────────────────────────────────────────


def transfers_enabled():
    conf = GlobalSettings.load()
    return bool(conf.collaboration_bindings_enabled
                and conf.collaboration_transfers_enabled)


def assert_transfers_enabled():
    if not transfers_enabled():
        # 404, matching the rest of the plane: a disabled feature is absent.
        raise TransferError("not_found", "Not found.", status=404)


def durable_enabled():
    """The flag AND a storage backend AND a scanner. Without a scanner nothing
    could ever become downloadable, so offering one would strand a file in
    quarantine; refuse at the door instead."""
    from . import scanning, storage

    conf = GlobalSettings.load()
    return bool(transfers_enabled()
                and conf.collaboration_durable_transfers_enabled
                and storage.get_storage() is not None
                and scanning.get_scanner() is not None)


# ── Names, types and warnings ─────────────────────────────────────────────

# Bidirectional overrides/isolates/marks: "invoice‮txt.exe" renders as
# "invoiceexe.txt". Never let a name reorder itself on screen.
_BIDI = frozenset("؜‎‏‪‫‬‭‮"
                  "⁦⁧⁨⁩")
# Characters Windows refuses in a file name. A browser on Windows would
# otherwise rewrite them at save time, so the name the recipient approved is
# not the name that lands on disk.
_WINDOWS_FORBIDDEN = frozenset('<>:"/\\|?*')
# Device names Windows reserves with ANY extension ("con.txt" is still CON).
_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}
    | {"com¹", "com²", "com³", "lpt¹", "lpt²", "lpt³"}
)


def sanitize_name(raw):
    """A display- and save-safe basename, or raise 400.

    Path separators of both kinds are treated as directories and dropped (only
    the last segment survives); NUL, control and bidirectional characters are
    removed; Windows-forbidden characters become ``_``; trailing dots and
    spaces (which Windows silently strips) go; a reserved device name is
    prefixed. Capped at 255 UTF-8 bytes, keeping the extension, so the name
    shown and the extension warned about are the real ones.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise TransferError("invalid_name", "A file name is required.", status=400)
    if len(raw) > RAW_NAME_MAX_CHARS:
        raise TransferError("invalid_name", "That file name is too long.", status=400)

    name = unicodedata.normalize("NFC", raw)
    name = re.split(r"[\\/]", name)[-1]
    out = []
    for ch in name:
        if ch in _BIDI or ch == "\x00" or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"):
            continue
        out.append("_" if ch in _WINDOWS_FORBIDDEN else ch)
    name = "".join(out).strip().rstrip(". ")
    if name in ("", ".", ".."):
        name = "file"

    stem = name.split(".", 1)[0].rstrip(" ").lower()
    if stem in _WINDOWS_RESERVED:
        name = f"_{name}"

    if len(name.encode("utf-8")) > NAME_MAX_BYTES:
        base, dot, ext = name.rpartition(".")
        ext = f".{ext}" if dot and base and len(ext.encode("utf-8")) <= 16 else ""
        keep = NAME_MAX_BYTES - len(ext.encode("utf-8"))
        head = (base if ext else name).encode("utf-8")[:keep].decode("utf-8", "ignore")
        name = head.rstrip(". ") + ext
    return name


def clean_mime(raw):
    """The declared MIME, lowercased, or ``""``. Always untrusted."""
    if raw in (None, ""):
        return ""
    if not isinstance(raw, str) or len(raw) > MIME_MAX_CHARS:
        raise TransferError("invalid_mime", "Malformed MIME type.", status=400)
    value = raw.strip().lower().split(";", 1)[0].strip()
    if not _MIME.match(value):
        raise TransferError("invalid_mime", "Malformed MIME type.", status=400)
    return value


_EXECUTABLE = frozenset({
    "exe", "msi", "msix", "msixbundle", "appx", "appxbundle", "bat", "cmd",
    "com", "scr", "pif", "cpl", "ps1", "psm1", "psd1", "vbs", "vbe", "js",
    "jse", "wsf", "wsh", "hta", "lnk", "reg", "jar", "sh", "bash", "zsh",
    "command", "app", "dmg", "pkg", "apk", "aab", "xapk", "deb", "rpm",
    "appimage", "run", "bin", "elf", "dll", "sys", "inf", "url", "iso", "img",
    "vhd", "vhdx", "library-ms", "settingcontent-ms",
})
_MACRO = frozenset({
    "docm", "dotm", "xlsm", "xltm", "xlam", "xlsb", "pptm", "potm", "ppsm",
    "ppam", "sldm",
})
_ARCHIVE = frozenset({
    "zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "tbz2", "xz", "txz", "zst",
    "cab", "arj", "lzh", "ace",
})
_ACTIVE = frozenset({"html", "htm", "xhtml", "shtml", "mht", "mhtml", "svg", "svgz", "xml"})
_EXECUTABLE_MIMES = frozenset({
    "application/x-msdownload", "application/x-msdos-program",
    "application/x-ms-installer", "application/x-msi",
    "application/vnd.microsoft.portable-executable",
    "application/x-executable", "application/x-sh", "application/x-bat",
    "application/java-archive", "application/vnd.android.package-archive",
    "application/x-apple-diskimage",
})

_WARNINGS = {
    "executable": "This is a program or script. Running it can change or "
                  "damage your computer. Only open it if you trust the sender "
                  "and expected it.",
    "macro": "This Office file can contain macros, which can run code when "
             "opened. Only enable editing or macros if you trust the sender.",
    "archive": "This is a compressed archive. What is inside has not been "
               "checked; look before you open anything from it.",
    "active": "This file can contain scripts. Save it and open it only if you "
              "trust the sender — it will not be opened in the browser.",
    "type_mismatch": "The sender's device described this file differently "
                     "from what its name says. Treat it with care.",
}


def _extension(name):
    base, dot, ext = name.rpartition(".")
    return ext.lower() if dot and base else ""


def warning_for(name, mime):
    """``{kind, detail}`` for a file that deserves a warning, else None.

    Classified on the **sanitized** name, so the extension warned about is the
    one the recipient will save. Hidden double extensions ("report.pdf.exe")
    are caught because only the last one counts.
    """
    ext = _extension(name)
    kind = None
    if ext in _EXECUTABLE or mime in _EXECUTABLE_MIMES:
        kind = "executable"
    elif ext in _MACRO or "macroenabled" in mime:
        kind = "macro"
    elif ext in _ARCHIVE:
        kind = "archive"
    elif ext in _ACTIVE or mime in ("text/html", "image/svg+xml", "application/xhtml+xml"):
        kind = "active"
    elif mime and ext and _mime_contradicts(ext, mime):
        kind = "type_mismatch"
    if kind is None:
        return None
    return {"kind": kind, "detail": _WARNINGS[kind]}


_PLAIN = {
    "pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
    "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "txt": "text/plain", "csv": "text/csv",
}


def _mime_contradicts(ext, mime):
    expected = _PLAIN.get(ext)
    return expected is not None and mime != expected


# ── Serialisation ─────────────────────────────────────────────────────────


def _person(user):
    name = (user.get_full_name() or "").strip() or user.username
    return {"user_id": str(user.id), "display_name": name}


def _iso(value):
    return value.isoformat() if value else None


def serialize(t):
    """The contract's ``Transfer`` shape, plus ``warning``.

    Never carries a binding id, an auth session, a profile id or a participant
    SID — those are the parties' own secrets. ``stream_id`` is null until
    ``start``.
    """
    return {
        "id": str(t.id),
        "version": t.version,
        "session": {"kind": "group", "id": str(t.session_id)} if t.session_id else None,
        "sender": _person(t.sender),
        "recipient": _person(t.recipient),
        "mode": t.mode,
        "state": t.state,
        "name": t.name,
        "mime": t.declared_mime or None,
        "size_bytes": t.size_bytes,
        "sha256": t.sha256,
        "warning": warning_for(t.name, t.declared_mime or ""),
        "offer_expires_at": _iso(t.offer_expires_at),
        "accepted_at": _iso(t.accepted_at),
        "expires_at": _iso(t.expires_at),
        "completed_at": _iso(t.completed_at),
        "reason": t.reason or None,
        "stream_id": str(t.stream_id) if t.stream_id else None,
        # Durable adds scan_state and download_available — never the storage
        # key, the upload id or any URL (api-contracts.md `Transfer` JSON).
        **(_durable_fields(t) if t.mode == "durable" else {}),
    }


def _durable_fields(t):
    return {
        "scan_state": t.scan_state or None,
        "download_available": _downloadable(t, timezone.now()),
    }


def _downloadable(t, now):
    return (t.state in (READY, RECEIVED) and t.scan_state == "clean"
            and t.storage_state == "stored"
            and t.expires_at is not None and now < t.expires_at)


# ── Bindings ──────────────────────────────────────────────────────────────


def _binding(binding_id):
    from . import bindings as binding_store

    try:
        uuid.UUID(str(binding_id))
    except (TypeError, ValueError):
        return None
    try:
        return binding_store.get(str(binding_id))
    except binding_store.StoreUnavailable:
        raise TransferError("dependency_unavailable",
                            "Collaboration is temporarily unavailable.", status=503)


def _own_binding(binding_id, principal):
    from . import bindings as binding_store

    record = _binding(binding_id)
    if record is None or not binding_store.owned_by(record, principal):
        raise TransferError("not_found", "No such binding.", status=404)
    return record


def _context_of(record):
    return {"context": record.get("context"),
            "profile_id": record.get("profile_id"),
            "auth_session_id": record.get("auth_sid")}


# ── Rate limit ────────────────────────────────────────────────────────────


def _rate_check(kind, user_id):
    """At most OFFERS_PER_MINUTE offers per sender, and per recipient.

    Fail-open on a cache error: losing the counter costs a burst of prompts,
    not authority, and the recipient still has to accept each one.
    """
    window = int(timezone.now().timestamp() // 60)
    key = f"collab:xfer:rate:{kind}:{user_id}:{window}"
    try:
        cache.add(key, 0, timeout=120)
        count = cache.incr(key)
    except Exception:  # noqa: BLE001
        return
    if count > OFFERS_PER_MINUTE:
        raise TransferError("rate_limited", "Too many file offers. Try again in a minute.",
                            status=429)


# ── Locking, expiry, transitions ──────────────────────────────────────────


def _load_party(transfer_id, principal, *, lock):
    """A transfer this principal is party to, or 404 (never 403)."""
    from sessions_app.models import FileTransfer

    try:
        uuid.UUID(str(transfer_id))
    except (TypeError, ValueError):
        raise TransferError("not_found", "No such transfer.", status=404)
    qs = FileTransfer.objects.select_related("sender", "recipient")
    if lock:
        qs = qs.select_for_update(of=("self",))
    t = qs.filter(id=transfer_id).first()
    if t is None or principal.user.id not in (t.sender_id, t.recipient_id):
        raise TransferError("not_found", "No such transfer.", status=404)
    return t


def _due(t, now):
    """The (state, reason) an elapsed deadline would write, or None."""
    if t.state == OFFERED and t.offer_expires_at and now >= t.offer_expires_at:
        return EXPIRED, "offer_timeout"
    if t.state == ACCEPTED and t.expires_at and now >= t.expires_at:
        return EXPIRED, "start_timeout"
    if t.state == SENDING and t.expires_at and now >= t.expires_at:
        return EXPIRED, "send_timeout"
    if t.state == UPLOADING and t.upload_expires_at and now >= t.upload_expires_at:
        return EXPIRED, "upload_timeout"
    if t.state == READY and t.expires_at and now >= t.expires_at:
        return EXPIRED, "retention"
    return None


def _apply(t, to_state, *, reason="", event_type, actor_user=None, now=None,
           fields=None, metadata=None):
    """One legal transition: bump version, persist, audit, notify after commit."""
    from sessions_app.models import CollaborationAuditEvent

    now = now or timezone.now()
    if t.state not in TRANSITIONS[to_state]:
        raise TransferError("invalid_state",
                            f"A {t.state} transfer cannot become {to_state}.", status=409)
    t.state = to_state
    t.version += 1
    if reason:
        t.reason = reason
    changed = {"state", "version", "reason"}
    for name, value in (fields or {}).items():
        setattr(t, name, value)
        changed.add(name)
    if to_state in TERMINAL and t.completed_at is None:
        t.completed_at = now
        changed.add("completed_at")
    # A durable object leaves storage on every end but `received` (which the
    # recipient may download again until retention). Quota stays held until
    # the deletion is confirmed by purge_storage, not by this line.
    purge = (t.mode == "durable" and to_state in TERMINAL and to_state != RECEIVED
             and t.storage_state in ("reserved", "stored"))
    if purge:
        t.storage_state = "deleting"
        changed.add("storage_state")
    t.save(update_fields=sorted(changed))
    if purge:
        _purge_after_commit(t.id)

    actor_ctx = None
    if actor_user is not None:
        actor_ctx = t.sender_context if actor_user.id == t.sender_id else t.recipient_context
    # Never the file name: CollaborationAuditEvent is not allowed to hold one.
    meta = {"size_bytes": t.size_bytes, "mode": t.mode}
    warning = warning_for(t.name, t.declared_mime or "")
    if warning:
        meta["warning"] = warning["kind"]
    meta.update(metadata or {})
    CollaborationAuditEvent.objects.create(
        actor_user=actor_user, actor_context=actor_ctx,
        event_type=event_type, resource_type="transfer", resource_id=str(t.id),
        resource_version=t.version, session_kind="group",
        session_id=t.session_id, reason=reason or "", metadata=meta,
    )
    _notify_after_commit(t)
    return t


def _notify_after_commit(t):
    transfer_id, version = str(t.id), t.version
    recipients = [
        {"binding_id": str(t.sender_binding_id) if t.sender_binding_id else None},
        {"binding_id": str(t.recipient_binding_id) if t.recipient_binding_id else None},
        {"user_id": t.sender_id, "context": (t.sender_context or {}).get("context")},
        {"user_id": t.recipient_id, "context": (t.recipient_context or {}).get("context")},
    ]

    def _publish():
        for kwargs in recipients:
            if not any(kwargs.values()):
                continue
            try:
                events.publish("transfer.changed", transfer_id, version, **kwargs)
            except Exception:  # noqa: BLE001 — a notification is never authority
                logger.warning("could not publish transfer.changed for %s",
                               transfer_id, exc_info=True)

    transaction.on_commit(_publish)


def _act(transfer_id, principal, fn):
    """Run ``fn(t, now)`` under the row lock, after applying any due deadline.

    A deadline that has passed is written down and **committed** before the
    caller is told 410 — raising inside the same atomic block would roll the
    expiry back and leave a stale row for the next reader to rediscover.
    """
    with transaction.atomic():
        t = _load_party(transfer_id, principal, lock=True)
        now = timezone.now()
        due = _due(t, now)
        if due is None:
            return fn(t, now)
        _apply(t, due[0], reason=due[1], event_type=f"transfer.{due[0]}", now=now)
    raise TransferError("expired", "This transfer has expired.", status=410)


def _check_version(t, expected_version):
    if expected_version is None or isinstance(expected_version, bool):
        raise TransferError("expected_version_required",
                            "expected_version is required.", status=400)
    try:
        expected = int(expected_version)
    except (TypeError, ValueError):
        raise TransferError("expected_version_required",
                            "expected_version must be an integer.", status=400)
    if expected != t.version:
        raise TransferError("version_conflict",
                            "This transfer changed since you last read it.", status=409)


def _assert_live(t):
    if t.state == EXPIRED:
        raise TransferError("expired", "This transfer has expired.", status=410)
    if t.state in TERMINAL:
        raise TransferError("invalid_state", f"This transfer is already {t.state}.",
                            status=409)


def _assert_binding_current(t, *, side):
    """The binding a party offered/accepted under is still alive, same SID.

    A binding whose SID changed is closed by its own heartbeat (3a5765df), so
    "still exists and still carries the SID we recorded" is "still the same
    connection". A different connection must make a new offer.
    """
    binding_id = t.sender_binding_id if side == "sender" else t.recipient_binding_id
    sid = t.sender_sid if side == "sender" else t.recipient_sid
    record = _binding(binding_id)
    if record is None or record.get("participant_sid") != sid:
        who = "You are" if side == "sender" else "The recipient is"
        raise TransferError("participant_disconnected",
                            f"{who} no longer connected to this room.", status=409)
    return record


# ── Public API ────────────────────────────────────────────────────────────


def offer(*, principal, sender_binding_id, recipient_binding_id, name, size_bytes,
          mime, sha256, mode):
    """Offer one file to one person in the same room. Never starts a send."""
    from sessions_app.models import FileTransfer, GroupSession
    from accounts.models import User

    assert_transfers_enabled()

    if mode == FileTransfer.MODE_DURABLE:
        if not durable_enabled():
            raise TransferError("unsupported_mode",
                                "Sending large files is not available yet.", status=422)
    elif mode != FileTransfer.MODE_REALTIME:
        raise TransferError("invalid_mode", "mode must be 'realtime' or 'durable'.",
                            status=400)

    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 1:
        raise TransferError("invalid_size", "size_bytes must be a positive integer.",
                            status=400)
    if mode == FileTransfer.MODE_REALTIME and size_bytes > MAX_REALTIME_BYTES:
        raise TransferError("too_large", "Files sent in a meeting can be at most 10 MB.",
                            status=413)
    if mode == FileTransfer.MODE_DURABLE:
        limit = GlobalSettings.load().durable_transfer_max_bytes
        if size_bytes > limit:
            raise TransferError("too_large",
                                f"Large files can be at most {limit // (1024 * 1024)} MB.",
                                status=413)
    digest = sha256.strip().lower() if isinstance(sha256, str) else ""
    if not _SHA256.match(digest):
        raise TransferError("invalid_sha256", "sha256 must be 64 hex characters.",
                            status=400)
    clean_name = sanitize_name(name)
    clean_type = clean_mime(mime)

    sender = _own_binding(sender_binding_id, principal)
    recipient = _binding(recipient_binding_id)
    if (recipient is None or recipient.get("session_kind") != "group"
            or recipient.get("session_id") != sender.get("session_id")):
        # 404 whether it never existed or is in another room: a binding id in
        # another room must not be distinguishable from a made-up one.
        raise TransferError("not_found", "That person is not in this room.", status=404)
    if recipient.get("user_id") == sender.get("user_id"):
        raise TransferError("self_transfer", "You cannot send a file to yourself.",
                            status=422)

    session = GroupSession.objects.filter(id=sender.get("session_id")).first()
    recipient_user = User.objects.filter(id=recipient.get("user_id")).first()
    if session is None or recipient_user is None:
        raise TransferError("not_found", "That person is not in this room.", status=404)

    _rate_check("from", principal.user.id)
    _rate_check("to", recipient_user.id)

    now = timezone.now()
    with transaction.atomic():
        t = FileTransfer.objects.create(
            session=session, sender=principal.user, recipient=recipient_user,
            sender_context=_context_of(sender), recipient_context=_context_of(recipient),
            sender_binding_id=sender["binding_id"], recipient_binding_id=recipient["binding_id"],
            sender_identity=sender.get("identity") or "",
            recipient_identity=recipient.get("identity") or "",
            sender_sid=sender.get("participant_sid") or "",
            recipient_sid=recipient.get("participant_sid") or "",
            mode=mode, state=OFFERED, version=1,
            name=clean_name, declared_mime=clean_type, size_bytes=size_bytes,
            sha256=digest, offer_expires_at=now + OFFER_TTL,
        )
        from sessions_app.models import CollaborationAuditEvent
        meta = {"size_bytes": size_bytes, "mode": t.mode}
        warning = warning_for(clean_name, clean_type)
        if warning:
            meta["warning"] = warning["kind"]
        CollaborationAuditEvent.objects.create(
            actor_user=principal.user, actor_context=t.sender_context,
            event_type="transfer.offered", resource_type="transfer",
            resource_id=str(t.id), resource_version=t.version, session_kind="group",
            session_id=session.id, metadata=meta,
        )
        _notify_after_commit(t)
    return FileTransfer.objects.select_related("sender", "recipient").get(id=t.id)


def read(transfer_id, *, principal):
    """Either party may read; a due deadline is applied first so a reader never
    sees "offered" on an offer that ran out."""
    with transaction.atomic():
        t = _load_party(transfer_id, principal, lock=True)
        due = _due(t, timezone.now())
        if due is not None:
            _apply(t, due[0], reason=due[1], event_type=f"transfer.{due[0]}")
        return t


def decide(transfer_id, *, principal, accept, expected_version):
    """The recipient, from the connection that was offered to, accepts or not."""
    assert_transfers_enabled()
    if not isinstance(accept, bool):
        raise TransferError("invalid_body", "accept must be true or false.", status=400)

    def _decide(t, now):
        if principal.user.id != t.recipient_id:
            # The sender cannot accept on the recipient's behalf. 404 keeps
            # the route from confirming which side the caller is on.
            raise TransferError("not_found", "No such transfer.", status=404)
        _assert_live(t)
        _check_version(t, expected_version)
        record = _assert_binding_current(t, side="recipient")
        from . import bindings as binding_store
        if not binding_store.owned_by(record, principal):
            raise TransferError("not_found", "No such transfer.", status=404)
        if not accept:
            return _apply(t, REJECTED, reason="declined", event_type="transfer.rejected",
                          actor_user=principal.user, now=now)
        return _apply(t, ACCEPTED, event_type="transfer.accepted",
                      actor_user=principal.user, now=now,
                      fields={"accepted_at": now, "expires_at": now + START_DEADLINE})

    return _act(transfer_id, principal, _decide)


def _control_conflict(t):
    from sessions_app.models import RemoteControlGrant
    from django.db.models import Q
    from .grants import DEVICE_RESERVING

    parties = [t.sender_id, t.recipient_id]
    return (RemoteControlGrant.objects
            .filter(schema_version=RemoteControlGrant.SCHEMA_V1,
                    session_id=t.session_id, status__in=DEVICE_RESERVING)
            .filter(Q(controller_id__in=parties) | Q(target_id__in=parties))
            .exists())


def start(transfer_id, *, principal, expected_version):
    """The sender begins. Reserves the concurrency slots; one use only.

    Returns ``(transfer, stream)`` where ``stream`` is exactly what the
    sender's byte stream must carry. ``destination_identity`` is the
    recipient's verified LiveKit identity, so the SFU delivers to that one
    participant and nobody else.
    """
    from sessions_app.models import FileTransfer, GroupSession
    from accounts.models import User
    from django.db.models import Q

    assert_transfers_enabled()

    def _start(t, now):
        if principal.user.id != t.sender_id:
            raise TransferError("not_found", "No such transfer.", status=404)
        _assert_live(t)
        _check_version(t, expected_version)
        if t.state != ACCEPTED:
            raise TransferError("not_accepted",
                                "The recipient has not accepted this file.", status=409)
        from . import bindings as binding_store
        sender = _assert_binding_current(t, side="sender")
        if not binding_store.owned_by(sender, principal):
            raise TransferError("not_found", "No such transfer.", status=404)
        if t.mode == FileTransfer.MODE_DURABLE:
            return _start_durable(t, now, principal)
        _assert_binding_current(t, side="recipient")
        if _control_conflict(t):
            raise TransferError("control_active",
                                "Files cannot be sent while remote control is on "
                                "between you. Stop control first.", status=409)

        # Reserve. The room row, then both users in id order — one order for
        # every start, so two concurrent starts cannot deadlock, and the
        # counts below are read by whoever holds the locks.
        GroupSession.objects.select_for_update().filter(id=t.session_id).exists()
        for uid in sorted([t.sender_id, t.recipient_id], key=str):
            User.objects.select_for_update().filter(id=uid).exists()
        active = FileTransfer.objects.filter(state=SENDING).exclude(id=t.id)
        if active.filter(session_id=t.session_id).count() >= MAX_ACTIVE_PER_ROOM:
            raise TransferError("room_busy",
                                "Too many files are being sent in this room. Try again shortly.",
                                status=409)
        for uid in (t.sender_id, t.recipient_id):
            if active.filter(Q(sender_id=uid) | Q(recipient_id=uid)).count() >= MAX_ACTIVE_PER_USER:
                raise TransferError("busy",
                                    "One of you is already sending or receiving two files. "
                                    "Wait for one to finish.", status=409)

        _apply(t, SENDING, event_type="transfer.started", actor_user=principal.user,
               now=now, fields={"stream_id": t.id, "expires_at": now + SEND_TIMEOUT})
        return t

    t = _act(transfer_id, principal, _start)
    if t.mode == FileTransfer.MODE_DURABLE:
        from .storage import PART_SIZE
        return t, {"upload_id": t.upload_id, "part_size_bytes": PART_SIZE,
                   "upload_expires_at": _iso(t.upload_expires_at)}
    stream = {
        "stream_id": str(t.stream_id),
        "topic": TOPIC,
        "destination_identity": t.recipient_identity,
        "attributes": {"v": "1", "transfer_id": str(t.id), "sha256": t.sha256,
                       "attempt": str(t.attempt)},
    }
    return t, stream


def receipt(transfer_id, *, principal, expected_version, bytes_received, sha256,
            result, reason=None):
    """The recipient's verdict — the only way a transfer becomes ``received``.

    Deliberately not gated on the feature flag: a send already under way when
    an operator turns transfers off still gets its verdict recorded, rather
    than being stranded in ``sending`` until its timeout.
    """
    if result not in ("verified", "failed"):
        raise TransferError("invalid_body", "result must be 'verified' or 'failed'.",
                            status=400)
    if isinstance(bytes_received, bool) or not isinstance(bytes_received, int) \
            or bytes_received < 0:
        raise TransferError("invalid_body", "bytes_received must be a non-negative integer.",
                            status=400)
    digest = sha256.strip().lower() if isinstance(sha256, str) else ""
    if result == "failed":
        if reason not in RECEIPT_FAILURE_REASONS:
            raise TransferError("invalid_reason", "Unknown failure reason.", status=400)
    elif reason not in (None, ""):
        raise TransferError("invalid_body", "A verified receipt carries no reason.",
                            status=400)

    def _receipt(t, now):
        if principal.user.id != t.recipient_id:
            # 🔴 The sender can never declare success.
            raise TransferError("not_found", "No such transfer.", status=404)
        _assert_live(t)
        _check_version(t, expected_version)
        if t.mode == "durable":
            # The server already verified a durable object; the recipient's
            # receipt only records that their copy matches. They may be long
            # gone from the room, so the check is the accepting context, not
            # a live binding.
            if t.state != READY:
                raise TransferError("invalid_state", "This file is not ready.", status=409)
            _assert_recipient_context(t, principal)
        else:
            if t.state != SENDING:
                raise TransferError("invalid_state", "This transfer has not started.",
                                    status=409)
            from . import bindings as binding_store
            record = _binding(t.recipient_binding_id)
            if record is None or not binding_store.owned_by(record, principal):
                raise TransferError("not_found", "No such transfer.", status=404)

        if result == "failed":
            return _apply(t, FAILED, reason=reason, event_type="transfer.failed",
                          actor_user=principal.user, now=now)
        # A "verified" that does not match what was offered is a failure, not
        # a success with a footnote — and it is recorded as one.
        if bytes_received != t.size_bytes:
            return _apply(t, FAILED, reason="size_mismatch", event_type="transfer.failed",
                          actor_user=principal.user, now=now)
        if digest != t.sha256:
            return _apply(t, FAILED, reason="hash_mismatch", event_type="transfer.failed",
                          actor_user=principal.user, now=now)
        return _apply(t, RECEIVED, event_type="transfer.received",
                      actor_user=principal.user, now=now)

    return _act(transfer_id, principal, _receipt)


def cancel(transfer_id, *, principal, reason):
    """Either party, any time before an end. Idempotent once cancelled.

    Not gated on the feature flag and needs no version: stopping always wins.
    """
    if reason not in CANCEL_REASONS:
        raise TransferError("invalid_reason", "Unknown cancel reason.", status=400)

    def _cancel(t, now):
        if t.state == CANCELLED:
            return t
        _assert_live(t)
        return _apply(t, CANCELLED, reason=reason, event_type="transfer.cancelled",
                      actor_user=principal.user, now=now,
                      metadata={"by": "sender" if principal.user.id == t.sender_id
                                else "recipient"})

    return _act(transfer_id, principal, _cancel)


# ── Cascades ──────────────────────────────────────────────────────────────


def _end_rows(ids, to_state, reason, event_type):
    from sessions_app.models import FileTransfer

    ended = 0
    for transfer_id in ids:
        with transaction.atomic():
            t = (FileTransfer.objects.select_for_update(of=("self",))
                 .filter(id=transfer_id).first())
            if t is None or t.state in TERMINAL:
                continue
            _apply(t, to_state, reason=reason, event_type=event_type)
            ended += 1
    return ended


def fail_for_binding(binding_id, *, reason="disconnected"):
    """A browser binding went away: its unfinished transfers fail.

    Page leave, a SID change, a lapsed heartbeat — the attempt cannot be
    resumed (the protocol: "reconnect/browser refresh fails the attempt").
    """
    from sessions_app.models import FileTransfer
    from django.db.models import Q

    if not binding_id:
        return 0
    # Durable rows past upload outlive the room — that is their point — and an
    # upload needs only the sender. So: before start, either side's leaving
    # ends it; during upload, only the sender's; after, nobody's.
    ids = list(FileTransfer.objects
               .filter(Q(state__in=(OFFERED, ACCEPTED, SENDING))
                       & (Q(sender_binding_id=binding_id) | Q(recipient_binding_id=binding_id))
                       | Q(state=UPLOADING, sender_binding_id=binding_id))
               .values_list("id", flat=True))
    return _end_rows(ids, FAILED, reason, "transfer.failed")


#: Rows whose progress depends on a live binding. Mirrors fail_for_binding.
def _binding_bound_q(binding_ids=None):
    from django.db.models import Q

    live = Q(state__in=(OFFERED, ACCEPTED, SENDING))
    if binding_ids is None:
        return live | Q(state=UPLOADING)
    return ((live & (Q(sender_binding_id__in=binding_ids)
                     | Q(recipient_binding_id__in=binding_ids)))
            | Q(state=UPLOADING, sender_binding_id__in=binding_ids))


def fail_for_departed_participant(session_id, identity, participant_sid):
    """LiveKit says this participant left the room: end what it was carrying.

    🔴 Found in a real browser (RC-019): only an explicit page-leave or a SID
    change ever called fail_for_binding. A tab or process that DIED left no
    page-leave, so its upload sat `uploading` until the one-hour deadline and
    the recipient watched it. LiveKit's signed ``participant_left`` is the
    server's evidence of the death, as it already is for a crashed companion
    (``livestream.views._end_grants_of_departed_companion``).

    Matched on the exact connection, never on the person: a binding whose
    record shows a DIFFERENT participant SID belongs to a reconnected tab, and
    a late ``left`` for the old connection must not kill the new one's work.
    A binding whose record is gone has lapsed — its owner stopped heart-beating
    — and is ended. If the store cannot be read, nothing is ended here; the
    sweep's ``fail_lapsed`` catches it. Can only end transfers, never start one.
    """
    from django.db.models import Q

    from sessions_app.models import FileTransfer

    from . import bindings as binding_store

    if not session_id or not identity:
        return 0
    rows = (FileTransfer.objects
            .filter(session_id=session_id)
            .filter(Q(sender_identity=identity) | Q(recipient_identity=identity))
            .filter(_binding_bound_q())
            .values_list("sender_identity", "sender_binding_id",
                         "recipient_identity", "recipient_binding_id"))
    candidates = set()
    for s_ident, s_bid, r_ident, r_bid in rows:
        if s_ident == identity and s_bid:
            candidates.add(str(s_bid))
        if r_ident == identity and r_bid:
            candidates.add(str(r_bid))
    ended = 0
    for bid in candidates:
        try:
            record = binding_store.get(bid)
        except binding_store.StoreUnavailable:
            continue
        if record is None or record.get("participant_sid") == participant_sid:
            ended += fail_for_binding(bid, reason="disconnected")
    return ended


#: A row this young may belong to a binding the store has not caught up with;
#: leave it to the next sweep rather than race it.
LAPSE_GRACE = timedelta(seconds=30)


def fail_lapsed(now=None):
    """Backstop for ``fail_for_departed_participant``: end every live transfer
    whose binding no longer exists, however it went (no webhook, a dropped
    webhook, a network that never reconnected). Such a transfer cannot
    progress anyway — every step re-checks its binding — so this only stops
    it from looking alive. Store errors end nothing."""
    from sessions_app.models import FileTransfer

    from . import bindings as binding_store

    now = now or timezone.now()
    rows = (FileTransfer.objects.filter(_binding_bound_q(), created_at__lte=now - LAPSE_GRACE)
            .values_list("state", "sender_binding_id", "recipient_binding_id"))
    bids = set()
    for state, s_bid, r_bid in rows:
        if s_bid:
            bids.add(str(s_bid))
        if r_bid and state != UPLOADING:
            bids.add(str(r_bid))
    ended = 0
    for bid in bids:
        try:
            if binding_store.get(bid) is not None:
                continue
        except binding_store.StoreUnavailable:
            return ended
        ended += fail_for_binding(bid, reason="disconnected")
    return ended


def cancel_for_control(session_id, user_ids):
    """Control was just approved between these people: stop their streams.

    Called after the grant's approval commits. Only ``sending`` rows: an
    accepted-but-unstarted one cannot start while the grant lives anyway.
    """
    from sessions_app.models import FileTransfer
    from django.db.models import Q

    users = [u for u in user_ids if u]
    if not session_id or not users:
        return 0
    ids = list(FileTransfer.objects
               .filter(state=SENDING, session_id=session_id)
               .filter(Q(sender_id__in=users) | Q(recipient_id__in=users))
               .values_list("id", flat=True))
    return _end_rows(ids, CANCELLED, "control_started", "transfer.cancelled")


# ── Durable transfers (RC-019) ────────────────────────────────────────────
#
# Everything below writes FileTransfer rows through _apply, like the rest of
# this module. ``storage`` moves bytes; ``scanning`` reads them; neither ever
# sets a state.


def _purge_after_commit(transfer_id):
    def _enqueue():
        try:
            from sessions_app.durable_tasks import purge_durable_transfer
            purge_durable_transfer.delay(str(transfer_id))
        except Exception:  # noqa: BLE001 — the sweep retries every `deleting` row
            logger.warning("could not enqueue purge for transfer %s", transfer_id,
                           exc_info=True)

    transaction.on_commit(_enqueue)


def _scan_after_commit(transfer_id):
    def _enqueue():
        try:
            from sessions_app.durable_tasks import scan_durable_transfer
            scan_durable_transfer.delay(str(transfer_id))
        except Exception:  # noqa: BLE001 — the sweep re-enqueues every pending scan
            logger.warning("could not enqueue scan for transfer %s", transfer_id,
                           exc_info=True)

    transaction.on_commit(_enqueue)


def _assert_recipient_context(t, principal):
    """The recipient, in the same account context (learner/teacher, profile)
    they accepted from. Same person, other profile = a stranger: 404."""
    ctx = t.recipient_context or {}
    if (principal.user.id != t.recipient_id
            or principal.context != ctx.get("context")
            or str(principal.profile_id or "") != str(ctx.get("profile_id") or "")):
        raise TransferError("not_found", "No such transfer.", status=404)


def _assert_sender_binding(t, principal):
    from . import bindings as binding_store

    record = _assert_binding_current(t, side="sender")
    if not binding_store.owned_by(record, principal):
        raise TransferError("not_found", "No such transfer.", status=404)


def _start_durable(t, now, principal):
    """Reserve the full declared size against the sender's quota, then open the
    upload. Called under the row lock from ``start``."""
    from accounts.models import User
    from sessions_app.models import FileTransfer

    from . import storage

    if not durable_enabled():
        raise TransferError("unsupported_mode",
                            "Sending large files is not available right now.", status=422)
    backend = storage.get_storage()
    conf = GlobalSettings.load()

    # The sender's row serialises every reservation they make, so two starts
    # racing for the last of the quota cannot both win.
    User.objects.select_for_update().filter(id=t.sender_id).exists()
    held = (FileTransfer.objects
            .filter(sender_id=t.sender_id, mode=FileTransfer.MODE_DURABLE,
                    storage_state__in=FileTransfer.STORAGE_HOLDING)
            .exclude(id=t.id)
            .aggregate(total=Sum("size_bytes"))["total"] or 0)
    if held + t.size_bytes > conf.durable_transfer_quota_bytes:
        raise TransferError("quota_exceeded",
                            "You have too many large files waiting to be collected. "
                            "Cancel one or wait for them to expire.", status=409)

    key = storage.new_key()
    try:
        upload_id = backend.create_upload(key, t.size_bytes)
    except storage.StorageUnavailable:
        logger.warning("durable storage unavailable starting transfer %s", t.id, exc_info=True)
        raise TransferError("dependency_unavailable",
                            "File storage is temporarily unavailable.", status=503)
    _apply(t, UPLOADING, event_type="transfer.upload_started", actor_user=principal.user,
           now=now, fields={
               "storage_backend": backend.name, "storage_key": key,
               "storage_state": FileTransfer.STORAGE_RESERVED, "upload_id": upload_id,
               "upload_expires_at": now + UPLOAD_TTL, "expires_at": now + UPLOAD_TTL,
           })
    return t


def upload_parts(transfer_id, *, principal, part_numbers, api_base):
    """Short-lived URLs for the named parts — at most 20 per call, each scoped
    to exactly one part of exactly this upload."""
    from . import storage

    assert_transfers_enabled()
    if (not isinstance(part_numbers, list) or not part_numbers
            or len(part_numbers) > storage.MAX_PARTS_PER_REQUEST):
        raise TransferError("invalid_body",
                            f"part_numbers must list 1 to {storage.MAX_PARTS_PER_REQUEST} parts.",
                            status=400)
    if any(isinstance(n, bool) or not isinstance(n, int) for n in part_numbers) \
            or len(set(part_numbers)) != len(part_numbers):
        raise TransferError("invalid_body", "part_numbers must be distinct integers.",
                            status=400)

    def _parts(t, now):
        if principal.user.id != t.sender_id or t.mode != "durable":
            raise TransferError("not_found", "No such transfer.", status=404)
        _assert_live(t)
        if t.state != UPLOADING:
            raise TransferError("invalid_state", "This transfer is not uploading.", status=409)
        _assert_sender_binding(t, principal)
        total = storage.part_count(t.size_bytes)
        if any(n < 1 or n > total for n in part_numbers):
            raise TransferError("invalid_part", f"This file has parts 1 to {total}.",
                                status=400)
        backend = storage.get_storage(t.storage_backend)
        if backend is None:
            raise TransferError("dependency_unavailable",
                                "File storage is temporarily unavailable.", status=503)
        try:
            urls = backend.part_urls(t, part_numbers, api_base=api_base)
        except storage.StorageUnavailable:
            raise TransferError("dependency_unavailable",
                                "File storage is temporarily unavailable.", status=503)
        expires = now + timedelta(seconds=storage.PART_URL_TTL_SECONDS)
        if t.upload_expires_at and expires > t.upload_expires_at:
            expires = t.upload_expires_at
        return {"parts": [{"number": n, "url": urls[n], "expires_at": _iso(expires)}
                          for n in part_numbers],
                "upload_expires_at": _iso(t.upload_expires_at)}

    return _act(transfer_id, principal, _parts)


def put_part(transfer_id, number, *, token, read, content_length=None):
    """The local backend's part upload. Authorised by the signed token alone —
    the same bearer capability a presigned S3 URL is — and only while the
    transfer is uploading and before its deadline. Returns the part's ETag."""
    from sessions_app.models import FileTransfer

    from . import storage

    assert_transfers_enabled()
    try:
        uuid.UUID(str(transfer_id))
    except (TypeError, ValueError):
        raise TransferError("not_found", "No such transfer.", status=404)
    t = FileTransfer.objects.filter(id=transfer_id).first()
    if t is None or t.mode != "durable" or t.storage_backend != "local":
        raise TransferError("not_found", "No such transfer.", status=404)
    if not storage.verify_part(token, t.id, t.upload_id, number):
        raise TransferError("invalid_token", "This upload link is invalid or has expired.",
                            status=403)
    if t.state != UPLOADING:
        raise TransferError("invalid_state", "This transfer is not uploading.", status=409)
    if t.upload_expires_at and timezone.now() >= t.upload_expires_at:
        raise TransferError("expired", "This upload has expired.", status=410)
    expected = storage.expected_part_size(t.size_bytes, number)
    if expected is None:
        raise TransferError("invalid_part", "There is no such part.", status=400)
    if content_length is not None and content_length > expected:
        raise TransferError("too_large", "This part is larger than its slot.", status=413)
    backend = storage.get_storage("local")
    try:
        return backend.put_part(t.storage_key, t.size_bytes, number, read)
    except storage.StorageError as exc:
        status = {"too_large": 413, "upload_closed": 409}.get(exc.code, 400)
        raise TransferError(exc.code, exc.detail, status=status)
    except storage.StorageUnavailable:
        logger.warning("could not store part %s of transfer %s", number, t.id, exc_info=True)
        raise TransferError("dependency_unavailable",
                            "File storage is temporarily unavailable.", status=503)


#: Storage refusals that mean the uploaded bytes are wrong for good. Anything
#: else (a missing part, a stale ETag) the sender can still put right.
_FATAL_UPLOAD = frozenset({"too_large", "part_size_mismatch", "size_mismatch"})


def complete_upload(transfer_id, *, principal, parts, expected_version):
    """Stitch the parts, check every part's real size, then quarantine for the
    scan. The SHA-256 is NOT trusted from anyone here — ``scanning`` computes
    it from the stored bytes."""
    from . import storage

    assert_transfers_enabled()
    fatal = {}

    def _complete(t, now):
        if principal.user.id != t.sender_id or t.mode != "durable":
            raise TransferError("not_found", "No such transfer.", status=404)
        _assert_live(t)
        _check_version(t, expected_version)
        if t.state != UPLOADING:
            raise TransferError("invalid_state", "This transfer is not uploading.", status=409)
        _assert_sender_binding(t, principal)
        backend = storage.get_storage(t.storage_backend)
        if backend is None:
            raise TransferError("dependency_unavailable",
                                "File storage is temporarily unavailable.", status=503)
        try:
            backend.complete(t.storage_key, t.upload_id, t.size_bytes, parts)
        except storage.StorageError as exc:
            if exc.code in _FATAL_UPLOAD:
                # Committed, then reported: the bytes are wrong and the upload
                # is over. _apply schedules the object's deletion.
                fatal["error"] = exc
                return _apply(t, FAILED, reason="size_mismatch", event_type="transfer.failed",
                              actor_user=principal.user, now=now,
                              metadata={"upload_error": exc.code})
            status = 400 if exc.code == "invalid_parts" else 409
            raise TransferError(exc.code, exc.detail, status=status)
        except storage.StorageUnavailable:
            logger.warning("could not complete upload of transfer %s", t.id, exc_info=True)
            raise TransferError("dependency_unavailable",
                                "File storage is temporarily unavailable.", status=503)
        _apply(t, SCANNING, event_type="transfer.uploaded", actor_user=principal.user,
               now=now, fields={"storage_state": "stored", "scan_state": "pending",
                                "expires_at": None})
        _scan_after_commit(t.id)
        return t

    t = _act(transfer_id, principal, _complete)
    if fatal:
        exc = fatal["error"]
        raise TransferError(exc.code, exc.detail, status=413 if exc.code == "too_large" else 422)
    return t


#: Audit rows for downloads: resource_id is the transfer, resource_version
#: the download's sequence number (1, 2, …), not the transfer's version.
DOWNLOAD_AUDIT_RESOURCE = "transfer_download"


def download(transfer_id, *, principal):
    """The recipient's file, as an HttpResponse — checked on **every** request:
    party, context, state, scan verdict, storage and retention."""
    from sessions_app.models import CollaborationAuditEvent

    from . import storage

    def _download(t, now):
        if t.mode != "durable":
            raise TransferError("not_found", "No such transfer.", status=404)
        _assert_recipient_context(t, principal)
        if not principal.user.is_active:
            raise TransferError("not_found", "No such transfer.", status=404)
        if t.state in TERMINAL and t.state != RECEIVED:
            raise TransferError("gone", "This file is no longer available.", status=410)
        if t.expires_at is not None and now >= t.expires_at and t.state == RECEIVED:
            raise TransferError("gone", "This file is no longer available.", status=410)
        if not _downloadable(t, now):
            raise TransferError("not_ready", "This file is not ready to download yet.",
                                status=409)
        # 🔴 Found behind a real nginx: the audit table allows ONE row per
        # (resource, version, event) — right for transitions, wrong for a
        # download, which changes no version. The second download of a ready
        # file hit that constraint and answered 500, for a file promised to
        # stay downloadable for days. Each download is its own audited thing,
        # numbered under this row's lock (``_act`` holds select_for_update),
        # so every one is recorded and none collides.
        downloads = CollaborationAuditEvent.objects.filter(
            resource_type=DOWNLOAD_AUDIT_RESOURCE, resource_id=str(t.id)).count()
        CollaborationAuditEvent.objects.create(
            actor_user=principal.user, actor_context=t.recipient_context,
            event_type="transfer.downloaded", resource_type=DOWNLOAD_AUDIT_RESOURCE,
            resource_id=str(t.id), resource_version=downloads + 1, session_kind="group",
            session_id=t.session_id,
            metadata={"size_bytes": t.size_bytes, "mode": t.mode,
                      "transfer_version": t.version},
        )
        return t

    t = _act(transfer_id, principal, _download)
    backend = storage.get_storage(t.storage_backend)
    if backend is None:
        raise TransferError("dependency_unavailable",
                            "File storage is temporarily unavailable.", status=503)
    try:
        return backend.download_response(t.storage_key, t.name,
                                         storage.safe_content_type(t.detected_mime))
    except storage.StorageError:
        logger.error("durable object missing for ready transfer %s", t.id)
        raise TransferError("gone", "This file is no longer available.", status=410)
    except storage.StorageUnavailable:
        raise TransferError("dependency_unavailable",
                            "File storage is temporarily unavailable.", status=503)


#: Scan outcomes that end the transfer, and the reason each records.
_SCAN_FAILURES = {
    "infected": "malware_found",
    "size_mismatch": "size_mismatch",
    "hash_mismatch": "hash_mismatch",
    "missing": "storage_lost",
    "refused": "scan_failed",
}


def record_scan(transfer_id, *, outcome, detail="", detected_mime=""):
    """The scanner's verdict, written by ``scanning.process`` only.

    ``clean`` is the one outcome that makes a file downloadable. ``error`` (the
    scanner or storage could not be reached) leaves it quarantined and counts
    an attempt; after MAX_SCAN_ATTEMPTS it fails closed. Idempotent: a verdict
    for a transfer no longer ``scanning`` changes nothing.
    """
    from sessions_app.models import FileTransfer

    now = timezone.now()
    with transaction.atomic():
        t = (FileTransfer.objects.select_for_update(of=("self",))
             .select_related("sender", "recipient").filter(id=transfer_id).first())
        if t is None or t.state != SCANNING:
            return None
        detail = (detail or "")[:128]
        if outcome == "clean":
            retention = timedelta(days=GlobalSettings.load().durable_transfer_retention_days)
            return _apply(t, READY, event_type="transfer.ready", now=now, fields={
                "scan_state": "clean", "scan_result": "", "scanned_at": now,
                "detected_mime": (detected_mime or "")[:120], "expires_at": now + retention,
            })
        if outcome in _SCAN_FAILURES:
            return _apply(t, FAILED, reason=_SCAN_FAILURES[outcome],
                          event_type="transfer.failed", now=now, fields={
                              "scan_state": "infected" if outcome == "infected" else "error",
                              "scan_result": detail, "scanned_at": now,
                          }, metadata={"scan": outcome})
        if outcome != "error":
            raise ValueError(f"unknown scan outcome {outcome!r}")
        t.scan_attempts += 1
        t.scan_state = "error"
        t.scan_result = detail
        if t.scan_attempts >= MAX_SCAN_ATTEMPTS:
            return _apply(t, FAILED, reason="scan_unavailable", event_type="transfer.failed",
                          now=now, fields={"scan_attempts": t.scan_attempts,
                                           "scan_state": "error", "scan_result": detail},
                          metadata={"scan": "unavailable"})
        # Not a state change: no version bump, nobody is notified. The file
        # simply stays quarantined until the next attempt.
        t.save(update_fields=["scan_attempts", "scan_state", "scan_result"])
        return t


def purge_storage(transfer_id):
    """Delete a ``deleting`` row's object; only then release its quota.

    Retried by the sweep until the backend confirms. Never bumps the version:
    where the bytes are is not part of the contract's ``Transfer``.
    """
    from sessions_app.models import FileTransfer

    from . import storage

    with transaction.atomic():
        t = (FileTransfer.objects.select_for_update(of=("self",))
             .filter(id=transfer_id).first())
        if t is None or t.storage_state != FileTransfer.STORAGE_DELETING:
            return False
        backend = storage.get_storage(t.storage_backend)
        if backend is None:
            logger.error("transfer %s is in backend %r, which is no longer configured; "
                         "its object cannot be deleted", t.id, t.storage_backend)
            return False
        try:
            backend.delete(t.storage_key, t.upload_id)
        except storage.StorageUnavailable:
            logger.warning("could not delete durable object for %s; will retry", t.id,
                           exc_info=True)
            return False
        t.storage_state = FileTransfer.STORAGE_DELETED
        t.upload_id = ""
        t.save(update_fields=["storage_state", "upload_id"])
        return True


def sweep_durable(now=None):
    """The independent safeguard behind every deadline (beat, every 5 min).

    Expires overdue uploads and retained files, retires `received` files at
    retention, retries pending deletes, lists the scans to (re)run, and
    deletes orphan objects no row accounts for. Returns what it did.
    """
    from sessions_app.models import FileTransfer

    from . import storage

    now = now or timezone.now()
    done = {"expired": 0, "retired": 0, "purged": 0, "orphans": 0, "rescan": [],
            "lapsed": 0}

    try:
        done["lapsed"] = fail_lapsed(now)
    except Exception:  # noqa: BLE001 — the rest of the sweep must still run
        logger.warning("lapsed-binding sweep failed", exc_info=True)

    overdue = (FileTransfer.objects.filter(mode=FileTransfer.MODE_DURABLE)
               .filter(Q(state=UPLOADING, upload_expires_at__lte=now)
                       | Q(state=READY, expires_at__lte=now)
                       | Q(state=OFFERED, offer_expires_at__lte=now)
                       | Q(state=ACCEPTED, expires_at__lte=now))
               .values_list("id", flat=True))
    for transfer_id in list(overdue):
        with transaction.atomic():
            t = (FileTransfer.objects.select_for_update(of=("self",))
                 .filter(id=transfer_id).first())
            due = _due(t, now) if t is not None else None
            if due is not None:
                _apply(t, due[0], reason=due[1], event_type=f"transfer.{due[0]}", now=now)
                done["expired"] += 1

    retired = (FileTransfer.objects
               .filter(mode=FileTransfer.MODE_DURABLE, state=RECEIVED,
                       storage_state=FileTransfer.STORAGE_STORED, expires_at__lte=now)
               .update(storage_state=FileTransfer.STORAGE_DELETING))
    done["retired"] = retired

    for transfer_id in list(FileTransfer.objects
                            .filter(storage_state=FileTransfer.STORAGE_DELETING)
                            .values_list("id", flat=True)):
        if purge_storage(transfer_id):
            done["purged"] += 1

    done["rescan"] = [str(i) for i in FileTransfer.objects
                      .filter(state=SCANNING, scan_state__in=("pending", "error"))
                      .values_list("id", flat=True)]

    backends = set(FileTransfer.objects.exclude(storage_backend="")
                   .values_list("storage_backend", flat=True).distinct())
    if storage.get_storage() is not None:
        backends.add(storage.get_storage().name)
    for name in backends:
        backend = storage.get_storage(name)
        if backend is None:
            continue
        try:
            for key, modified, upload_id in list(backend.stored_keys()):
                if now - modified < storage.ORPHAN_GRACE:
                    continue
                if FileTransfer.objects.filter(
                        storage_key=key,
                        storage_state__in=(FileTransfer.STORAGE_RESERVED,
                                           FileTransfer.STORAGE_STORED)).exists():
                    continue
                backend.delete(key, upload_id)
                done["orphans"] += 1
        except storage.StorageUnavailable:
            logger.warning("orphan reconciliation skipped for %s backend", name, exc_info=True)
    return done
