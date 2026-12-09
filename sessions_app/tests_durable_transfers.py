"""RC-019 — durable quarantine transfers, over the real routes.

Storage is the real local backend in a temp directory. The scanner is the real
``ClamdScanner`` talking clamd's INSTREAM protocol over a real socket to
``FakeClamd`` below, which answers the way clamd does — so the framing, the
reply parsing and every failure path run for real; only the signature
database is fake.

What is asserted is observable behaviour through HTTP:

* nothing can be uploaded before the recipient accepts, and only the sender
  can upload, with links that are scoped to one part and expire;
* the server measures every part and hashes the whole object itself — a
  wrong size, excess bytes or a wrong digest never becomes downloadable;
* malware, an archive bomb, an encrypted archive, a scanner refusal or a
  scanner outage never become downloadable (fail closed);
* only the recipient, in the context they accepted from, can download — not
  the sender, not staff, not the same person in another profile — and only
  until retention, with attachment + nosniff;
* the full declared size is reserved against quota before any URL is issued,
  and released only once deletion is confirmed;
* a durable file outlives the room once uploaded; an upload does not outlive
  the sender's connection.

Not covered here (needs PostgreSQL / a real clamd / a real bucket): row-lock
contention under true concurrency, clamd's own archive unpacking, and the S3
backend against a live endpoint — see ``tests_durable_storage.py`` for the S3
backend against a recorded client.
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import socket
import socketserver
import struct
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import timedelta
from unittest import mock
from urllib.parse import urlsplit

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from accounts.models import User
from global_settings.models import GlobalSettings
from sessions_app.collaboration import scanning, storage
from sessions_app.collaboration import transfers as xfer
from sessions_app.models import CollaborationAuditEvent, FileTransfer

from .tests_collaboration_policy import BASE, ORIGIN
from .tests_private_transfers import TransferTestBase

# Built at runtime so the repo itself never carries a scanner-tripping string.
EICAR = ("X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*").encode()
PART = 1024  # storage.PART_SIZE is patched down so multi-part runs in milliseconds


# ── A clamd that answers like clamd ───────────────────────────────────────


class FakeClamd:
    """INSTREAM over TCP. Modes: ``ok`` (scan), ``down`` (refuse connections),
    ``mute`` (never answer), ``error`` (answer ERROR)."""

    MAX_SCAN_SIZE = 64 * 1024          # models clamd's MaxScanSize for archives
    STREAM_MAX = 8 * 1024 * 1024       # models StreamMaxLength

    def __init__(self):
        self.mode = "ok"
        self.scans = 0
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                sock = self.request
                cmd = b""
                while not cmd.endswith(b"\0"):
                    piece = sock.recv(1)
                    if not piece:
                        return
                    cmd += piece
                if cmd == b"zPING\0":
                    sock.sendall(b"PONG\0")
                    return
                data = bytearray()
                while True:
                    head = self._exact(4)
                    if head is None:
                        return
                    (n,) = struct.unpack("!L", head)
                    if n == 0:
                        break
                    body = self._exact(n)
                    if body is None:
                        return
                    data += body
                    if len(data) > fake.STREAM_MAX:
                        sock.sendall(b"INSTREAM size limit exceeded. ERROR\0")
                        return
                fake.scans += 1
                if fake.mode == "mute":
                    time.sleep(3)
                    return
                if fake.mode == "error":
                    sock.sendall(b"stream: Can't allocate memory ERROR\0")
                    return
                sock.sendall(f"stream: {fake.verdict(bytes(data))}\0".encode())

            def _exact(self, n):
                buf = b""
                while len(buf) < n:
                    piece = self.request.recv(n - len(buf))
                    if not piece:
                        return None
                    buf += piece
                return buf

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def verdict(self, data):
        if EICAR in data:
            return "Eicar-Test-Signature FOUND"
        if data.startswith(b"PK\x03\x04"):
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = zf.infolist()
                if any(i.flag_bits & 0x1 for i in infos):
                    return "Heuristics.Encrypted.Zip FOUND"      # AlertEncrypted yes
                if sum(i.file_size for i in infos) > self.MAX_SCAN_SIZE:
                    return "Heuristics.Limits.Exceeded.MaxScanSize FOUND"  # AlertExceedsMax
        return "OK"

    @property
    def address(self):
        return f"tcp://127.0.0.1:{self.port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ── Base ──────────────────────────────────────────────────────────────────


class DurableTestBase(TransferTestBase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.clamd = FakeClamd()

    @classmethod
    def tearDownClass(cls):
        cls.clamd.stop()
        super().tearDownClass()

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="durable-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.clamd.mode = "ok"
        self.settings_cm = override_settings(
            COLLAB_DURABLE_STORAGE="local", COLLAB_DURABLE_ROOT=self.root,
            COLLAB_CLAMD_ADDRESS=self.clamd.address, COLLAB_CLAMD_TIMEOUT_SECONDS=2,
            MEDIA_SERVED_BY_NGINX=False,
        )
        self.settings_cm.enable()
        self.addCleanup(self.settings_cm.disable)
        part = mock.patch.object(storage, "PART_SIZE", PART)
        part.start()
        self.addCleanup(part.stop)
        super().setUp()
        conf = GlobalSettings.load()
        conf.collaboration_durable_transfers_enabled = True
        conf.save(update_fields=["collaboration_durable_transfers_enabled"])

    # -- flow helpers -----------------------------------------------------

    def d_offer(self, data, name="big.pdf", client=None, sender_binding=None,
                recipient_binding=None, **over):
        body = self.offer_body(sender_binding, recipient_binding, name=name,
                               size_bytes=len(data), mime="application/pdf",
                               sha256=hashlib.sha256(data).hexdigest(), mode="durable")
        body.update(over)
        return self.call(client or self.c_student, "/transfers/", body)

    def d_started(self, data, **over):
        res = self.d_offer(data, **over)
        self.assertEqual(res.status_code, 201, res.content)
        t = self.accept(res.json())
        res = self.start(t)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def part_urls(self, transfer_id, numbers, client=None):
        return self.call(client or self.c_student, f"/transfers/{transfer_id}/upload-parts/",
                         {"part_numbers": numbers})

    def put(self, url, payload, client=None):
        bits = urlsplit(url)
        return (client or self.client).generic(
            "PUT", f"{bits.path}?{bits.query}", payload,
            content_type="application/octet-stream", HTTP_ORIGIN=ORIGIN)

    def upload_all(self, transfer_id, data):
        n = storage.part_count(len(data))
        res = self.part_urls(transfer_id, list(range(1, n + 1)))
        self.assertEqual(res.status_code, 200, res.content)
        etags = []
        for p in res.json()["parts"]:
            i = p["number"]
            r = self.put(p["url"], data[(i - 1) * PART: i * PART])
            self.assertEqual(r.status_code, 200, r.content)
            etags.append({"number": i, "etag": r["ETag"].strip('"')})
        return etags

    def complete(self, transfer, parts, client=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.call(client or self.c_student,
                             f"/transfers/{transfer['id']}/upload-complete/",
                             {"parts": parts, "expected_version": transfer["version"]})

    def ready(self, data, **over):
        started = self.d_started(data, **over)
        t = started["transfer"]
        res = self.complete(t, self.upload_all(t["id"], data))
        self.assertEqual(res.status_code, 200, res.content)
        return started, res.json()

    def row(self, t):
        return FileTransfer.objects.get(id=t["id"] if isinstance(t, dict) else t)

    def download(self, t, client=None):
        return self.get(client or self.c_student2, f"/transfers/{t['id']}/download/")

    def body(self, response):
        return b"".join(response.streaming_content) if response.streaming else response.content

    def objects_on_disk(self):
        found = []
        for dirpath, _dirs, files in os.walk(self.root):
            found += [os.path.join(dirpath, f) for f in files]
        return found


DATA = (b"%PDF-1.7\n" + bytes(range(256)) * 12)[:3000]  # 3 parts of 1024


# ── The whole path ────────────────────────────────────────────────────────


class HappyPathTests(DurableTestBase):

    def test_offer_accept_upload_scan_download_receipt(self):
        scans = self.clamd.scans
        started, done = self.ready(DATA)
        self.assertEqual(self.clamd.scans, scans + 1)  # really went over the socket
        self.assertEqual(started["part_size_bytes"], PART)
        self.assertIn("upload_id", started)
        self.assertEqual(started["transfer"]["state"], "uploading")
        self.assertEqual(done["state"], "scanning")

        row = self.row(started["transfer"])
        self.assertEqual(row.state, "ready")
        self.assertEqual(row.scan_state, "clean")
        self.assertEqual(row.detected_mime, "application/pdf")

        t = self.get(self.c_student2, f"/transfers/{row.id}/").json()
        self.assertEqual(t["scan_state"], "clean")
        self.assertTrue(t["download_available"])
        for secret in ("storage_key", "upload_id", "url"):
            self.assertNotIn(secret, t)

        res = self.download(t)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.body(res), DATA)
        self.assertTrue(res["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(res["X-Content-Type-Options"], "nosniff")
        self.assertEqual(res["Content-Type"], "application/pdf")
        self.assertIn("sandbox", res["Content-Security-Policy"])
        self.assertTrue(CollaborationAuditEvent.objects.filter(
            resource_id=str(row.id), event_type="transfer.downloaded").exists())

        res = self.receipt(t, bytes_received=len(DATA), sha256=row.sha256)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["state"], "received")
        # Received is not the end of access: the recipient may fetch it again
        # until retention.
        self.assertEqual(self.download(res.json()).status_code, 200)

    def test_realtime_shape_is_unchanged(self):
        t = self.offer()
        self.assertNotIn("scan_state", t)
        self.assertNotIn("download_available", t)

    def test_server_type_wins_over_the_declared_one(self):
        html = b"<!doctype html><script>alert(1)</script>" + b" " * 100
        started, _ = self.ready(html, name="notes.pdf")
        res = self.download(started["transfer"])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.row(started["transfer"]).detected_mime, "text/html")
        self.assertEqual(res["Content-Type"], "application/octet-stream")
        self.assertTrue(res["Content-Disposition"].startswith("attachment;"))

    @override_settings(MEDIA_SERVED_BY_NGINX=True)
    def test_behind_nginx_the_bytes_leave_through_an_internal_location(self):
        started, _ = self.ready(DATA)
        res = self.download(started["transfer"])
        key = self.row(started["transfer"]).storage_key
        self.assertEqual(res["X-Accel-Redirect"], f"/internal-transfers/{key[:2]}/{key}/object")
        self.assertEqual(res.content, b"")


# ── Gates ─────────────────────────────────────────────────────────────────


class GateTests(DurableTestBase):

    def test_refused_while_the_flag_is_off(self):
        conf = GlobalSettings.load()
        conf.collaboration_durable_transfers_enabled = False
        conf.save()
        res = self.d_offer(DATA)
        self.assertEqual((res.status_code, res.json()["code"]), (422, "unsupported_mode"))

    def test_refused_without_storage(self):
        with override_settings(COLLAB_DURABLE_STORAGE=""):
            res = self.d_offer(DATA)
        self.assertEqual((res.status_code, res.json()["code"]), (422, "unsupported_mode"))

    def test_refused_without_a_scanner(self):
        with override_settings(COLLAB_CLAMD_ADDRESS=""):
            res = self.d_offer(DATA)
        self.assertEqual((res.status_code, res.json()["code"]), (422, "unsupported_mode"))

    def test_size_limit_is_the_admin_setting(self):
        conf = GlobalSettings.load()
        conf.durable_transfer_max_bytes = 2048
        conf.save()
        res = self.d_offer(DATA)
        self.assertEqual((res.status_code, res.json()["code"]), (413, "too_large"))

    def test_a_durable_file_may_exceed_the_realtime_cap(self):
        with mock.patch.object(xfer, "MAX_REALTIME_BYTES", 100):
            self.assertEqual(self.d_offer(DATA).status_code, 201)

    def test_nothing_uploads_before_the_recipient_accepts(self):
        t = self.d_offer(DATA).json()
        self.assertEqual(self.start(t).json()["code"], "not_accepted")
        res = self.part_urls(t["id"], [1])
        self.assertEqual((res.status_code, res.json()["code"]), (409, "invalid_state"))
        self.assertEqual(self.objects_on_disk(), [])

    def test_only_the_sender_gets_part_urls(self):
        t = self.d_started(DATA)["transfer"]
        for client in (self.c_student2, self.c_host):
            self.assertEqual(self.part_urls(t["id"], [1], client=client).status_code, 404)

    def test_part_numbers_are_bounded(self):
        t = self.d_started(DATA)["transfer"]
        for bad in ([], [0], [4], [1, 1], ["1"], list(range(1, 22))):
            self.assertEqual(self.part_urls(t["id"], bad).status_code, 400, bad)

    def test_control_does_not_block_a_durable_upload(self):
        # Durable bytes never touch the data channel control rides on.
        with mock.patch.object(xfer, "_control_conflict", return_value=True):
            self.d_started(DATA)

    def test_upload_routes_need_the_usual_boundary(self):
        t = self.d_started(DATA)["transfer"]
        res = self.post(self.c_student, f"/transfers/{t['id']}/upload-parts/",
                        {"part_numbers": [1]}, idem=None)
        self.assertEqual(res.status_code, 400)
        res = self.post(self.c_student, f"/transfers/{t['id']}/upload-parts/",
                        {"part_numbers": [1]}, origin="https://evil.example")
        self.assertEqual(res.status_code, 403)


# ── Part links ────────────────────────────────────────────────────────────


class TransferLimitsTests(DurableTestBase):

    def test_with_storage_scanner_and_flag_the_snapshot_offers_large_files(self):
        res = self.get(self.c_student, f"/snapshot/?binding_id={self.b_student}")
        limits = res.json()["transfer_limits"]
        self.assertTrue(limits["large_files"])
        self.assertEqual(limits["large_max_bytes"],
                         GlobalSettings.load().durable_transfer_max_bytes)

    def test_switching_the_flag_off_takes_large_files_away(self):
        conf = GlobalSettings.load()
        conf.collaboration_durable_transfers_enabled = False
        conf.save(update_fields=["collaboration_durable_transfers_enabled"])
        res = self.get(self.c_student, f"/snapshot/?binding_id={self.b_student}")
        self.assertFalse(res.json()["transfer_limits"]["large_files"])


class PartLinkTests(DurableTestBase):

    def setUp(self):
        super().setUp()
        self.t = self.d_started(DATA)["transfer"]
        self.urls = {p["number"]: p["url"]
                     for p in self.part_urls(self.t["id"], [1, 2, 3]).json()["parts"]}

    def test_a_link_writes_only_its_own_part(self):
        bits = urlsplit(self.urls[1])
        wrong = self.urls[2].split("?")[0] + "?" + bits.query
        self.assertEqual(self.put(wrong, DATA[PART:2 * PART]).status_code, 403)

    def test_a_link_for_one_transfer_cannot_write_another(self):
        other = self.d_started(DATA[:500], name="other.pdf")["transfer"]
        token = urlsplit(self.urls[1]).query
        path = urlsplit(self.urls[1]).path.replace(self.t["id"], other["id"])
        self.assertEqual(self.put(f"http://testserver{path}?{token}", DATA[:500]).status_code, 403)

    def test_a_link_expires_after_five_minutes(self):
        later = time.time() + storage.PART_URL_TTL_SECONDS + 5
        with mock.patch("django.core.signing.time.time", return_value=later):
            res = self.put(self.urls[1], DATA[:PART])
        self.assertEqual((res.status_code, res.json()["code"]), (403, "invalid_token"))

    def test_no_token_no_write(self):
        self.assertEqual(self.put(self.urls[1].split("?")[0] + "?token=", DATA[:PART]).status_code,
                         403)

    def test_excess_bytes_are_refused_and_never_stored(self):
        res = self.put(self.urls[1], DATA[:PART] + b"x")
        self.assertEqual((res.status_code, res.json()["code"]), (413, "too_large"))
        self.assertEqual([p for p in self.objects_on_disk() if p.endswith("/1")], [])

    def test_a_short_part_is_refused(self):
        res = self.put(self.urls[1], DATA[:PART - 1])
        self.assertEqual((res.status_code, res.json()["code"]), (400, "part_size_mismatch"))

    def test_no_writes_after_the_upload_deadline(self):
        FileTransfer.objects.filter(id=self.t["id"]).update(
            upload_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.put(self.urls[1], DATA[:PART]).status_code, 410)

    def test_no_writes_once_cancelled(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.call(self.c_student, f"/transfers/{self.t['id']}/cancel/",
                      {"reason": "user_cancel"})
        # The purge retired the upload id, so the link no longer verifies: a
        # refusal that says nothing about the transfer to whoever holds it.
        self.assertEqual(self.put(self.urls[1], DATA[:PART]).status_code, 403)
        self.assertEqual(self.objects_on_disk(), [])


# ── Completion ────────────────────────────────────────────────────────────


class CompleteTests(DurableTestBase):

    def test_a_missing_part_can_still_be_sent(self):
        started = self.d_started(DATA)
        t = started["transfer"]
        etags = self.upload_all(t["id"], DATA)
        res = self.complete(t, etags[:2])
        self.assertEqual((res.status_code, res.json()["code"]), (409, "parts_incomplete"))
        self.assertEqual(self.row(t).state, "uploading")
        self.assertEqual(self.complete(t, etags).status_code, 200)

    def test_a_wrong_etag_is_refused(self):
        t = self.d_started(DATA)["transfer"]
        etags = self.upload_all(t["id"], DATA)
        etags[0]["etag"] = "0" * 32
        res = self.complete(t, etags)
        self.assertEqual((res.status_code, res.json()["code"]), (409, "etag_mismatch"))

    def test_only_the_sender_completes(self):
        t = self.d_started(DATA)["transfer"]
        etags = self.upload_all(t["id"], DATA)
        self.assertEqual(self.complete(t, etags, client=self.c_student2).status_code, 404)

    def test_digest_is_computed_by_the_server_not_trusted(self):
        # Offer one digest, upload other bytes of the same length.
        lie = bytes(reversed(DATA))
        started = self.d_started(DATA)
        t = started["transfer"]
        self.complete(t, self.upload_all(t["id"], lie))
        row = self.row(t)
        self.assertEqual((row.state, row.reason), ("failed", "hash_mismatch"))
        self.assertEqual(self.download(t).status_code, 410)
        self.assertEqual(row.storage_state, "deleted")
        self.assertEqual(self.objects_on_disk(), [])


# ── The scanner ───────────────────────────────────────────────────────────


class ScanTests(DurableTestBase):

    def assert_blocked(self, data, reason, name="file.bin"):
        started, _ = self.ready(data, name=name)
        row = self.row(started["transfer"])
        self.assertEqual((row.state, row.reason), ("failed", reason), row.scan_result)
        res = self.download(started["transfer"])
        self.assertEqual(res.status_code, 410)
        self.assertEqual(row.storage_state, "deleted")
        self.assertEqual(self.objects_on_disk(), [])
        return row

    def test_malware_is_never_downloadable(self):
        row = self.assert_blocked(EICAR + b"\n", "malware_found")
        self.assertEqual(row.scan_state, "infected")
        self.assertEqual(row.scan_result, "Eicar-Test-Signature")

    def test_an_archive_bomb_is_never_downloadable(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("zeros.bin", b"\0" * (4 * 1024 * 1024))
        bomb = buf.getvalue()
        self.assertLess(len(bomb), 10 * 1024)  # tiny on the wire, 4 MiB unpacked
        row = self.assert_blocked(bomb, "malware_found", name="report.zip")
        self.assertIn("Limits.Exceeded", row.scan_result)

    def test_an_encrypted_archive_is_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("secret.txt", b"hello")
        raw = bytearray(buf.getvalue())
        # Set the "encrypted" flag on both headers: what clamd keys on.
        raw[6] |= 0x1
        cd = raw.rfind(b"PK\x01\x02")
        raw[cd + 8] |= 0x1
        row = self.assert_blocked(bytes(raw), "malware_found", name="secret.zip")
        self.assertIn("Encrypted", row.scan_result)

    def test_a_scanner_refusal_fails_closed(self):
        self.clamd.mode = "error"
        row = self.assert_blocked(DATA, "scan_failed")
        self.assertEqual(row.scan_state, "error")

    def test_an_outage_keeps_the_file_quarantined_then_recovers(self):
        with override_settings(COLLAB_CLAMD_ADDRESS=f"tcp://127.0.0.1:{_closed_port()}"):
            started, _ = self.ready(DATA)
            row = self.row(started["transfer"])
            self.assertEqual((row.state, row.scan_state, row.scan_attempts),
                             ("scanning", "error", 1))
            res = self.download(started["transfer"])
            self.assertEqual((res.status_code, res.json()["code"]), (409, "not_ready"))
            self.assertFalse(self.get(self.c_student2,
                                      f"/transfers/{row.id}/").json()["download_available"])
        # The scanner is back; the sweep picks it up.
        from sessions_app.durable_tasks import sweep_durable_transfers
        sweep_durable_transfers()
        self.assertEqual(self.row(row.id).state, "ready")

    def test_a_scanner_that_never_answers_is_an_outage_not_a_pass(self):
        self.clamd.mode = "mute"
        started, _ = self.ready(DATA)
        row = self.row(started["transfer"])
        self.assertEqual((row.state, row.scan_state), ("scanning", "error"))

    def test_a_long_outage_fails_closed(self):
        with override_settings(COLLAB_CLAMD_ADDRESS=f"tcp://127.0.0.1:{_closed_port()}"):
            started, _ = self.ready(DATA)
            for _ in range(xfer.MAX_SCAN_ATTEMPTS):
                scanning.process(started["transfer"]["id"])
        row = self.row(started["transfer"])
        self.assertEqual((row.state, row.reason), ("failed", "scan_unavailable"))

    def test_an_unconfigured_scanner_never_releases_a_file(self):
        started, _ = self.ready(DATA)
        FileTransfer.objects.filter(id=started["transfer"]["id"]).update(
            state="scanning", scan_state="pending")
        with override_settings(COLLAB_CLAMD_ADDRESS=""):
            self.assertEqual(scanning.process(started["transfer"]["id"]), "error")
        self.assertEqual(self.row(started["transfer"]).state, "scanning")

    def test_a_timed_out_task_counts_an_attempt(self):
        from celery.exceptions import SoftTimeLimitExceeded
        with mock.patch.object(scanning.ClamdScanner, "scan",
                               side_effect=SoftTimeLimitExceeded()):
            started, _ = self.ready(DATA)
        row = self.row(started["transfer"])
        self.assertEqual((row.state, row.scan_attempts), ("scanning", 1))
        self.assertEqual(row.scan_result, "SoftTimeLimitExceeded")

    def test_reply_parsing(self):
        parse = scanning.ClamdScanner.parse
        self.assertEqual(parse("stream: OK"), (True, ""))
        self.assertEqual(parse("stream: Win.Trojan.X FOUND"), (False, "Win.Trojan.X"))
        with self.assertRaises(scanning.ScannerRefused):
            parse("INSTREAM size limit exceeded. ERROR")
        for bad in ("", "stream: maybe"):
            with self.assertRaises(scanning.ScannerUnavailable):
                parse(bad)

    def test_stream_limit_is_a_refusal(self):
        self.clamd.STREAM_MAX = 100
        try:
            row = self.assert_blocked(DATA, "scan_failed")
        finally:
            self.clamd.STREAM_MAX = FakeClamd.STREAM_MAX
        self.assertIn("size limit", row.scan_result)

    def test_ping(self):
        self.assertTrue(scanning.get_scanner().ping())


# ── Who may download ──────────────────────────────────────────────────────


class DownloadAccessTests(DurableTestBase):

    def setUp(self):
        super().setUp()
        self.started, _ = self.ready(DATA)
        self.t = self.started["transfer"]

    def test_the_sender_cannot_download(self):
        self.assertEqual(self.download(self.t, client=self.c_student).status_code, 404)

    def test_a_stranger_cannot_download(self):
        self.assertEqual(self.download(self.t, client=self.c_host).status_code, 404)

    def test_staff_cannot_download(self):
        staff = User.objects.create_user(username="ops", email="ops@test.example",
                                         password="x", is_staff=True, is_superuser=True)
        self.assertEqual(self.download(self.t, client=self.client_for(staff)).status_code, 404)

    def test_the_recipient_in_another_profile_cannot_download(self):
        other = self.client_for(self.student2, profile="p2")
        self.assertEqual(self.download(self.t, client=other).status_code, 404)

    def test_anonymous_cannot_download(self):
        self.client.logout()
        res = self.client.get(f"{BASE}/transfers/{self.t['id']}/download/")
        self.assertIn(res.status_code, (401, 403))

    def test_a_made_up_id_is_a_plain_404(self):
        self.assertEqual(self.download({"id": str(uuid.uuid4())}).status_code, 404)

    def test_access_survives_the_room(self):
        # Both bindings gone: the meeting is over.
        cache.delete(f"collab:binding:{self.b_student}")
        cache.delete(f"collab:binding:{self.b_student2}")
        xfer.fail_for_binding(self.b_student)
        xfer.fail_for_binding(self.b_student2)
        self.assertEqual(self.row(self.t).state, "ready")
        self.assertEqual(self.download(self.t).status_code, 200)

    def test_retention_ends_access_and_deletes_the_object(self):
        FileTransfer.objects.filter(id=self.t["id"]).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        with self.captureOnCommitCallbacks(execute=True):
            res = self.download(self.t)
        self.assertEqual(res.status_code, 410)
        row = self.row(self.t)
        self.assertEqual((row.state, row.reason, row.storage_state),
                         ("expired", "retention", "deleted"))
        self.assertEqual(self.objects_on_disk(), [])

    def test_received_files_are_retired_at_retention_by_the_sweep(self):
        row = self.row(self.t)
        self.receipt(self.get(self.c_student2, f"/transfers/{row.id}/").json(),
                     bytes_received=len(DATA), sha256=row.sha256)
        FileTransfer.objects.filter(id=row.id).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.download(self.t).status_code, 410)
        xfer.sweep_durable()
        row = self.row(self.t)
        self.assertEqual((row.state, row.storage_state), ("received", "deleted"))
        self.assertEqual(self.objects_on_disk(), [])

    def test_the_sender_can_withdraw_a_ready_file(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.call(self.c_student, f"/transfers/{self.t['id']}/cancel/",
                            {"reason": "user_cancel"})
        self.assertEqual(res.json()["state"], "cancelled")
        self.assertEqual(self.download(self.t).status_code, 410)
        self.assertEqual(self.objects_on_disk(), [])

    def test_the_object_is_not_under_public_media(self):
        from django.conf import settings
        key = self.row(self.t).storage_key
        media = os.path.realpath(settings.MEDIA_ROOT)
        for path in self.objects_on_disk():
            self.assertFalse(os.path.realpath(path).startswith(media + os.sep))
            self.assertNotIn(self.t["name"], path)  # random key, never the file name
        self.assertTrue(any(key in p for p in self.objects_on_disk()))
        # And the secure media view refuses the path even if someone guessed it.
        res = self.client.get(f"/media/{key[:2]}/{key}/object")
        self.assertIn(res.status_code, (403, 404))

    def test_the_system_check_refuses_a_root_under_media(self):
        from django.conf import settings
        with override_settings(COLLAB_DURABLE_ROOT=os.path.join(settings.MEDIA_ROOT, "x")):
            errors = storage.durable_root_check(None)
        self.assertEqual([e.id for e in errors], ["sessions_app.E001"])


# ── Quota ─────────────────────────────────────────────────────────────────


class QuotaTests(DurableTestBase):

    def setUp(self):
        super().setUp()
        conf = GlobalSettings.load()
        conf.durable_transfer_quota_bytes = 5000
        conf.save()

    def test_the_full_size_is_reserved_at_start(self):
        self.d_started(DATA)                                    # 3000 held
        res = self.d_offer(DATA, name="b.pdf")
        t = self.accept(res.json())
        res = self.start(t)                                     # 6000 > 5000
        self.assertEqual((res.status_code, res.json()["code"]), (409, "quota_exceeded"))
        self.assertEqual(self.row(t).storage_state, "none")

    def test_quota_is_released_only_after_confirmed_deletion(self):
        first = self.d_started(DATA)["transfer"]
        with mock.patch.object(storage.LocalStorage, "delete",
                               side_effect=storage.StorageUnavailable("disk")):
            with self.captureOnCommitCallbacks(execute=True):
                self.call(self.c_student, f"/transfers/{first['id']}/cancel/",
                          {"reason": "user_cancel"})
            self.assertEqual(self.row(first).storage_state, "deleting")
            t = self.accept(self.d_offer(DATA, name="b.pdf").json())
            self.assertEqual(self.start(t).json()["code"], "quota_exceeded")
        xfer.sweep_durable()                                    # storage is back
        self.assertEqual(self.row(first).storage_state, "deleted")
        t = self.accept(self.d_offer(DATA, name="c.pdf").json())
        self.assertEqual(self.start(t).status_code, 200)

    def test_quota_is_per_sender(self):
        self.d_started(DATA)
        res = self.d_offer(DATA, client=self.c_student2, sender_binding=self.b_student2,
                           recipient_binding=self.b_student)
        t = self.accept(res.json(), client=self.c_student)
        self.assertEqual(self.start(t, client=self.c_student2).status_code, 200)


# ── Connections, deadlines and the sweep ──────────────────────────────────


class LifecycleTests(DurableTestBase):

    def test_an_upload_fails_when_the_sender_leaves(self):
        t = self.d_started(DATA)["transfer"]
        with self.captureOnCommitCallbacks(execute=True):
            xfer.fail_for_binding(self.b_student)
        row = self.row(t)
        self.assertEqual((row.state, row.storage_state), ("failed", "deleted"))

    def test_an_upload_survives_the_recipient_leaving(self):
        t = self.d_started(DATA)["transfer"]
        xfer.fail_for_binding(self.b_student2)
        self.assertEqual(self.row(t).state, "uploading")

    def test_the_sweep_expires_an_abandoned_upload(self):
        t = self.d_started(DATA)["transfer"]
        self.upload_all(t["id"], DATA)
        FileTransfer.objects.filter(id=t["id"]).update(
            upload_expires_at=timezone.now() - timedelta(seconds=1))
        with self.captureOnCommitCallbacks(execute=True):
            done = xfer.sweep_durable()
        self.assertEqual(done["expired"], 1)
        row = self.row(t)
        self.assertEqual((row.state, row.reason), ("expired", "upload_timeout"))
        xfer.sweep_durable()
        self.assertEqual(self.row(t).storage_state, "deleted")
        self.assertEqual(self.objects_on_disk(), [])

    def test_orphans_are_reconciled_after_a_grace_period(self):
        backend = storage.get_storage()
        key = storage.new_key()
        backend.create_upload(key, 10)
        self.assertEqual(xfer.sweep_durable()["orphans"], 0)      # too young
        later = timezone.now() + storage.ORPHAN_GRACE + timedelta(minutes=1)
        self.assertEqual(xfer.sweep_durable(now=later)["orphans"], 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, key[:2], key)))

    def test_the_sweep_never_touches_a_live_object(self):
        started, _ = self.ready(DATA)
        later = timezone.now() + storage.ORPHAN_GRACE + timedelta(minutes=1)
        FileTransfer.objects.filter(id=started["transfer"]["id"]).update(
            expires_at=later + timedelta(days=1))
        self.assertEqual(xfer.sweep_durable(now=later)["orphans"], 0)
        self.assertEqual(self.download(started["transfer"]).status_code, 200)

    def test_a_late_verdict_cannot_revive_a_cancelled_transfer(self):
        t = self.d_started(DATA)["transfer"]
        with self.captureOnCommitCallbacks(execute=False):
            self.complete(t, self.upload_all(t["id"], DATA))
        self.call(self.c_student, f"/transfers/{t['id']}/cancel/", {"reason": "user_cancel"})
        xfer.record_scan(t["id"], outcome="clean")
        self.assertEqual(self.row(t).state, "cancelled")


# ── A participant who vanishes (found in a real browser) ──────────────────


class DepartedParticipantTests(DurableTestBase):
    """🔴 Found by RC-019's real-browser run: a sender whose tab died mid-upload
    left no page-leave, so only the one-hour upload deadline ever ended the
    transfer, and the recipient's card read "uploading…" the whole time."""

    def left(self, user, sid):
        from types import SimpleNamespace

        from livestream import views as lv

        event = SimpleNamespace(
            event="participant_left",
            room=SimpleNamespace(name=self.session.room_name),
            participant=SimpleNamespace(identity=f"{user.id}_{self.session.id}", sid=sid))
        with self.captureOnCommitCallbacks(execute=True):
            lv._handle_participant_left(event)

    def test_livekit_left_for_the_uploading_sender_fails_it_and_deletes_the_parts(self):
        started = self.d_started(DATA)
        t = started["transfer"]
        res = self.part_urls(t["id"], [1])
        self.assertEqual(self.put(res.json()["parts"][0]["url"], DATA[:PART]).status_code, 200)
        self.assertTrue(self.objects_on_disk())

        with self.captureOnCommitCallbacks(execute=True):
            self.left(self.student, f"PA_{self.student.username}")

        row = self.row(t)
        self.assertEqual((row.state, row.reason), ("failed", "disconnected"))
        xfer.purge_storage(row.id)  # the purge task, run inline
        self.assertEqual(self.objects_on_disk(), [])

    def test_a_late_left_for_a_replaced_connection_ends_nothing(self):
        # The binding's record now carries a NEW SID: the tab reconnected and
        # this `left` is for the connection it replaced.
        started = self.d_started(DATA)
        self.left(self.student, "PA_the_old_connection")
        self.assertEqual(self.row(started["transfer"]).state, "uploading")

    def test_a_binding_that_already_lapsed_is_ended(self):
        started = self.d_started(DATA)
        cache.delete(f"collab:binding:{self.b_student}")
        self.left(self.student, "PA_whatever")
        self.assertEqual(self.row(started["transfer"]).state, "failed")

    def test_the_recipient_leaving_does_not_stop_an_upload(self):
        # A durable file is for collecting later; it outlives the recipient.
        started = self.d_started(DATA)
        self.left(self.student2, f"PA_{self.student2.username}")
        self.assertEqual(self.row(started["transfer"]).state, "uploading")

    def test_a_ready_file_outlives_its_sender(self):
        started, _ = self.ready(DATA)
        self.left(self.student, f"PA_{self.student.username}")
        self.assertEqual(self.row(started["transfer"]).state, "ready")

    def test_someone_else_leaving_ends_nothing(self):
        started = self.d_started(DATA)
        self.left(self.host, f"PA_{self.host.username}")
        self.assertEqual(self.row(started["transfer"]).state, "uploading")

    def test_an_unreadable_store_ends_nothing_here(self):
        from sessions_app.collaboration import bindings as binding_store

        started = self.d_started(DATA)
        with mock.patch.object(binding_store, "get",
                               side_effect=binding_store.StoreUnavailable()):
            self.left(self.student, f"PA_{self.student.username}")
        self.assertEqual(self.row(started["transfer"]).state, "uploading")

    def test_a_realtime_send_is_ended_too(self):
        started = self.started()   # realtime: sending
        self.left(self.student2, f"PA_{self.student2.username}")
        self.assertEqual(self.state(started["transfer"]), "failed")


class LapsedBindingSweepTests(DurableTestBase):

    def age(self, t, seconds=60):
        FileTransfer.objects.filter(id=t["id"]).update(
            created_at=timezone.now() - timedelta(seconds=seconds))

    def test_the_sweep_ends_an_upload_whose_sender_binding_is_gone(self):
        started = self.d_started(DATA)
        self.age(started["transfer"])
        cache.delete(f"collab:binding:{self.b_student}")
        with self.captureOnCommitCallbacks(execute=True):
            done = xfer.sweep_durable()
        self.assertEqual(done["lapsed"], 1)
        row = self.row(started["transfer"])
        self.assertEqual((row.state, row.reason), ("failed", "disconnected"))

    def test_it_leaves_live_bindings_alone(self):
        started = self.d_started(DATA)
        self.age(started["transfer"])
        self.assertEqual(xfer.fail_lapsed(), 0)
        self.assertEqual(self.row(started["transfer"]).state, "uploading")

    def test_a_gone_recipient_does_not_end_an_upload(self):
        started = self.d_started(DATA)
        self.age(started["transfer"])
        cache.delete(f"collab:binding:{self.b_student2}")
        self.assertEqual(xfer.fail_lapsed(), 0)

    def test_a_brand_new_row_gets_a_grace_period(self):
        started = self.d_started(DATA)
        cache.delete(f"collab:binding:{self.b_student}")
        self.assertEqual(xfer.fail_lapsed(), 0)
        self.assertEqual(self.row(started["transfer"]).state, "uploading")

    def test_an_unreadable_store_ends_nothing(self):
        from sessions_app.collaboration import bindings as binding_store

        started = self.d_started(DATA)
        self.age(started["transfer"])
        with mock.patch.object(binding_store, "get",
                               side_effect=binding_store.StoreUnavailable()):
            self.assertEqual(xfer.fail_lapsed(), 0)


class RepeatDownloadTests(DurableTestBase):
    """🔴 Found behind a real nginx: the second download of a ready file
    violated the audit table's one-row-per-version constraint and answered
    500. A durable file is downloadable until retention, so repeats are normal
    (a lost file, a second device, a browser that retried)."""

    def test_a_file_downloads_again_and_again_and_every_download_is_audited(self):
        started, _ = self.ready(DATA)
        t = started["transfer"]
        for _ in range(3):
            res = self.download(t)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(self.body(res), DATA)
        events = CollaborationAuditEvent.objects.filter(
            resource_id=str(t["id"]), event_type="transfer.downloaded").order_by("resource_version")
        self.assertEqual([e.resource_version for e in events], [1, 2, 3])
        self.assertEqual({e.resource_type for e in events}, {xfer.DOWNLOAD_AUDIT_RESOURCE})
        self.assertTrue(all(e.metadata["transfer_version"] == self.row(t).version for e in events))
