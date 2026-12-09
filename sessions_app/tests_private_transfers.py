"""RC-017 — private file transfer consent, over the real routes.

What these assert is observable authorization behaviour, through HTTP with
real CSRF, Origin and idempotency, not the service's helpers in isolation:

* who may offer, accept, start, confirm and cancel — and that everyone else
  gets a 404 that says nothing;
* nothing can start before the recipient accepts, and only the recipient can
  ever make a transfer ``received``;
* a cancelled transfer stays cancelled whatever arrives late;
* the concurrency caps hold, connection changes fail the attempt, and
  control between the same two people blocks and stops file streams;
* the server never takes a byte of the file.

The owner's 2026-12-09 decisions are pinned too: anyone in the room may send
to anyone (no role, course or broadcast/recording rule), and risky types are
**warned about, not refused**.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from global_settings.models import GlobalSettings
from sessions_app.collaboration import grants as grant_svc
from sessions_app.collaboration import transfers as xfer
from sessions_app.collaboration.policy import Principal
from sessions_app.models import (
    CollaborationAuditEvent, FileTransfer, GroupSession, GroupSessionParticipant,
)

from .tests_collaboration_grant_routes import GrantRouteBase
from .tests_collaboration_policy import BASE, ORIGIN, CollaborationTestBase

SHA = "a" * 64
OTHER_SHA = "b" * 64


class TransferTestBase(CollaborationTestBase):

    def setUp(self):
        super().setUp()
        conf = GlobalSettings.load()
        conf.collaboration_transfers_enabled = True
        conf.save(update_fields=["collaboration_transfers_enabled"])
        self.b_student = self.store_binding(self.student)
        self.b_student2 = self.store_binding(self.student2)
        self.b_host = self.store_binding(self.host)
        self.c_student = self.client_for(self.student)
        self.c_student2 = self.client_for(self.student2)
        self.c_host = self.client_for(self.host)

    # -- fixtures ---------------------------------------------------------

    def store_binding(self, user, session=None, sid=None, auth_sid="sess-1"):
        """A live binding written straight to the store (RC-006 owns the
        HTTP bind flow and its LiveKit roster check)."""
        session = session or self.session
        binding_id = str(uuid.uuid4())
        cache.set(f"collab:binding:{binding_id}", json.dumps({
            "binding_id": binding_id, "user_id": str(user.id),
            "auth_sid": auth_sid, "context": "learner", "profile_id": "p1",
            "session_kind": "group", "session_id": str(session.id),
            "room_name": session.room_name,
            "identity": f"{user.id}_{session.id}",
            "participant_sid": sid or f"PA_{user.username}",
            "capabilities": ["pointer.move"],
            "created_at": time.time(), "heartbeat_at": time.time(),
        }), timeout=600)
        return binding_id

    def call(self, client, path, body, idem=None):
        return self.post(client, path, body, idem=idem or str(uuid.uuid4()))

    def get(self, client, path):
        return client.get(f"{BASE}{path}", HTTP_ORIGIN=ORIGIN)

    def offer_body(self, sender_binding=None, recipient_binding=None, **over):
        body = {"sender_binding_id": sender_binding or self.b_student,
                "recipient_binding_id": recipient_binding or self.b_student2,
                "name": "notes.pdf", "size_bytes": 1234, "mime": "application/pdf",
                "sha256": SHA, "mode": "realtime"}
        body.update(over)
        return body

    def offer(self, client=None, **over):
        res = self.call(client or self.c_student, "/transfers/", self.offer_body(**over))
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()

    def accept(self, t, client=None):
        res = self.call(client or self.c_student2, f"/transfers/{t['id']}/decision/",
                        {"accept": True, "expected_version": t["version"]})
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def start(self, t, client=None):
        return self.call(client or self.c_student, f"/transfers/{t['id']}/start/",
                         {"expected_version": t["version"]})

    def started(self, **over):
        t = self.accept(self.offer(**over))
        res = self.start(t)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def receipt(self, t, client=None, **over):
        body = {"expected_version": t["version"], "bytes_received": 1234,
                "sha256": SHA, "result": "verified"}
        body.update(over)
        return self.call(client or self.c_student2, f"/transfers/{t['id']}/receipt/", body)

    def state(self, t):
        return FileTransfer.objects.get(id=t["id"]).state


class HappyPathTests(TransferTestBase):

    def test_offer_accept_start_verified_receipt(self):
        t = self.offer()
        self.assertEqual(t["state"], "offered")
        self.assertEqual(t["sender"]["user_id"], str(self.student.id))
        self.assertEqual(t["recipient"]["user_id"], str(self.student2.id))
        self.assertIsNone(t["stream_id"])
        self.assertIsNone(t["warning"])

        t = self.accept(t)
        self.assertEqual(t["state"], "accepted")

        res = self.start(t)
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(sorted(body), ["attributes", "destination_identity",
                                        "stream_id", "topic", "transfer"])
        self.assertEqual(body["topic"], "shiksha.file.bytes.v1")
        self.assertEqual(body["stream_id"], t["id"])
        self.assertEqual(body["destination_identity"],
                         f"{self.student2.id}_{self.session.id}")
        self.assertEqual(body["attributes"], {"v": "1", "transfer_id": t["id"],
                                              "sha256": SHA, "attempt": "1"})
        self.assertEqual(body["transfer"]["state"], "sending")

        res = self.receipt(body["transfer"])
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["state"], "received")
        self.assertIsNotNone(res.json()["completed_at"])

    def test_the_response_carries_no_party_secrets(self):
        t = self.offer()
        text = json.dumps(t)
        for secret in (self.b_student, self.b_student2, "sess-1", "PA_rc6student"):
            self.assertNotIn(secret, text)

    def test_either_party_reads_it_and_nobody_else(self):
        t = self.offer()
        self.assertEqual(self.get(self.c_student, f"/transfers/{t['id']}/").status_code, 200)
        self.assertEqual(self.get(self.c_student2, f"/transfers/{t['id']}/").status_code, 200)
        for user in (self.host, self.outsider):
            res = self.get(self.client_for(user), f"/transfers/{t['id']}/")
            self.assertEqual(res.status_code, 404, user)

    def test_the_snapshot_lists_it_in_the_same_shape(self):
        t = self.offer()
        res = self.get(self.c_student2, f"/snapshot/?binding_id={self.b_student2}")
        self.assertEqual(res.status_code, 200, res.content)
        listed = res.json()["transfers"]
        self.assertEqual([x["id"] for x in listed], [t["id"]])
        self.assertEqual(sorted(listed[0]), sorted(t))


class TransferLimitsSnapshotTests(TransferTestBase):
    """The browser learns the cap up front (10 MB while there is no scanner)."""

    def test_without_a_scanner_the_snapshot_says_10_mb_and_no_large_files(self):
        with override_settings(COLLAB_CLAMD_ADDRESS=""):
            res = self.get(self.c_student, f"/snapshot/?binding_id={self.b_student}")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["transfer_limits"], {
            "realtime_max_bytes": 10 * 1024 * 1024,
            "large_files": False, "large_max_bytes": None})


class NoFileBytesTests(TransferTestBase):
    """Zero file bytes at the backend, by construction: no route takes any."""

    def test_an_offer_carrying_content_is_refused(self):
        res = self.call(self.c_student, "/transfers/",
                        self.offer_body(content="aGVsbG8="))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "unknown_fields")
        self.assertFalse(FileTransfer.objects.exists())

    def test_a_receipt_carrying_content_is_refused(self):
        t = self.started()["transfer"]
        body = {"expected_version": t["version"], "bytes_received": 1234,
                "sha256": SHA, "result": "verified", "content": "aGVsbG8="}
        res = self.call(self.c_student2, f"/transfers/{t['id']}/receipt/", body)
        self.assertEqual(res.json()["code"], "unknown_fields")
        self.assertEqual(self.state(t), "sending")

    def test_the_model_has_nowhere_to_put_bytes(self):
        kinds = {f.get_internal_type() for f in FileTransfer._meta.get_fields()
                 if hasattr(f, "get_internal_type")}
        self.assertFalse(kinds & {"BinaryField", "FileField", "ImageField"})


class WhoMayActTests(TransferTestBase):

    def test_an_unrelated_recipient_binding_id_is_404(self):
        res = self.call(self.c_student, "/transfers/",
                        self.offer_body(recipient_binding=str(uuid.uuid4())))
        self.assertEqual(res.status_code, 404)

    def test_a_recipient_in_another_room_is_404(self):
        other = GroupSession.objects.create(
            host=self.host, subject_name="Maths", course_title="C10", topic="t",
            scheduled_date=timezone.now().date(), scheduled_time=timezone.now().time(),
            duration_minutes=30, status="live", session_type="instant",
            short_code="RC017B", room_name="rc017-room-b")
        elsewhere = self.store_binding(self.student2, session=other, sid="PA_elsewhere")
        res = self.call(self.c_student, "/transfers/",
                        self.offer_body(recipient_binding=elsewhere))
        self.assertEqual(res.status_code, 404)
        self.assertFalse(FileTransfer.objects.exists())

    def test_someone_elses_binding_cannot_be_the_sender(self):
        """A body naming another person's binding as the sender gets nowhere."""
        res = self.call(self.c_host, "/transfers/", self.offer_body())
        self.assertEqual(res.status_code, 404)

    def test_the_same_account_in_another_context_cannot_use_the_binding(self):
        client = self.client_for(self.student, sid="sess-OTHER")
        res = self.call(client, "/transfers/", self.offer_body())
        self.assertEqual(res.status_code, 404)

    def test_you_cannot_send_to_yourself(self):
        mine = self.store_binding(self.student, sid="PA_second_tab")
        res = self.call(self.c_student, "/transfers/",
                        self.offer_body(recipient_binding=mine))
        self.assertEqual(res.status_code, 422)
        self.assertEqual(res.json()["code"], "self_transfer")

    def test_the_sender_cannot_accept_for_the_recipient(self):
        t = self.offer()
        res = self.call(self.c_student, f"/transfers/{t['id']}/decision/",
                        {"accept": True, "expected_version": 1})
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.state(t), "offered")

    def test_the_recipient_cannot_start_it(self):
        t = self.accept(self.offer())
        res = self.start(t, client=self.c_student2)
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.state(t), "accepted")

    def test_the_sender_can_never_declare_success(self):
        t = self.started()["transfer"]
        res = self.receipt(t, client=self.c_student)
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.state(t), "sending")

    def test_a_stranger_cannot_cancel(self):
        t = self.offer()
        res = self.call(self.c_host, f"/transfers/{t['id']}/cancel/",
                        {"reason": "user_cancel"})
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.state(t), "offered")


class ConsentTests(TransferTestBase):

    def test_start_before_acceptance_is_refused(self):
        t = self.offer()
        res = self.start(t)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "not_accepted")
        self.assertIsNone(FileTransfer.objects.get(id=t["id"]).stream_id)

    def test_a_rejected_offer_can_never_start(self):
        t = self.offer()
        res = self.call(self.c_student2, f"/transfers/{t['id']}/decision/",
                        {"accept": False, "expected_version": 1})
        self.assertEqual(res.json()["state"], "rejected")
        self.assertEqual(self.start(res.json()).status_code, 409)

    def test_a_stale_version_is_a_conflict(self):
        t = self.offer()
        res = self.call(self.c_student2, f"/transfers/{t['id']}/decision/",
                        {"accept": True, "expected_version": 7})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "version_conflict")

    def test_start_is_one_use(self):
        t = self.started()["transfer"]
        res = self.call(self.c_student, f"/transfers/{t['id']}/start/",
                        {"expected_version": t["version"]})
        self.assertEqual(res.status_code, 409)

    def test_an_unanswered_offer_expires(self):
        t = self.offer()
        FileTransfer.objects.filter(id=t["id"]).update(
            offer_expires_at=timezone.now() - timedelta(seconds=1))
        res = self.call(self.c_student2, f"/transfers/{t['id']}/decision/",
                        {"accept": True, "expected_version": 1})
        self.assertEqual(res.status_code, 410)
        # Written down, not just reported: the next reader sees it too.
        row = FileTransfer.objects.get(id=t["id"])
        self.assertEqual((row.state, row.reason), ("expired", "offer_timeout"))

    def test_an_accepted_transfer_not_started_in_time_expires(self):
        t = self.accept(self.offer())
        FileTransfer.objects.filter(id=t["id"]).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.start(t).status_code, 410)
        self.assertEqual(self.state(t), "expired")


class ReceiptTests(TransferTestBase):

    def test_a_wrong_size_is_recorded_as_failed(self):
        t = self.started()["transfer"]
        res = self.receipt(t, bytes_received=1233)
        self.assertEqual((res.json()["state"], res.json()["reason"]),
                         ("failed", "size_mismatch"))

    def test_a_wrong_hash_is_recorded_as_failed(self):
        t = self.started()["transfer"]
        res = self.receipt(t, sha256=OTHER_SHA)
        self.assertEqual((res.json()["state"], res.json()["reason"]),
                         ("failed", "hash_mismatch"))

    def test_the_recipient_can_report_a_failure(self):
        t = self.started()["transfer"]
        res = self.receipt(t, result="failed", reason="aborted", bytes_received=10)
        self.assertEqual((res.json()["state"], res.json()["reason"]), ("failed", "aborted"))

    def test_a_receipt_before_start_is_refused(self):
        t = self.accept(self.offer())
        res = self.receipt(t)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.state(t), "accepted")

    def test_a_cancelled_transfer_ignores_a_late_receipt(self):
        """Cancelled at 99%, then the recipient's verified receipt arrives."""
        t = self.started()["transfer"]
        res = self.call(self.c_student, f"/transfers/{t['id']}/cancel/",
                        {"reason": "user_cancel"})
        self.assertEqual(res.json()["state"], "cancelled")
        late = self.receipt(res.json())
        self.assertEqual(late.status_code, 409)
        late_old_version = self.receipt(t)
        self.assertEqual(late_old_version.status_code, 409)
        self.assertEqual(self.state(t), "cancelled")

    def test_cancel_is_idempotent(self):
        t = self.offer()
        a = self.call(self.c_student2, f"/transfers/{t['id']}/cancel/", {"reason": "user_cancel"})
        b = self.call(self.c_student, f"/transfers/{t['id']}/cancel/", {"reason": "user_cancel"})
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(a.json()["version"], b.json()["version"])

    def test_a_received_transfer_cannot_be_cancelled_after_the_fact(self):
        t = self.started()["transfer"]
        done = self.receipt(t).json()
        res = self.call(self.c_student, f"/transfers/{t['id']}/cancel/", {"reason": "user_cancel"})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.state(done), "received")

    def test_cancel_works_with_the_feature_switched_off(self):
        t = self.started()["transfer"]
        GlobalSettings.objects.update(collaboration_transfers_enabled=False)
        res = self.call(self.c_student2, f"/transfers/{t['id']}/cancel/", {"reason": "user_cancel"})
        self.assertEqual(res.status_code, 200)


class ConnectionTests(TransferTestBase):

    def test_a_recipient_whose_connection_changed_cannot_receive_a_start(self):
        t = self.accept(self.offer())
        # The recipient's binding now reports a different SID (a reconnect the
        # heartbeat has not yet closed).
        record = json.loads(cache.get(f"collab:binding:{self.b_student2}"))
        record["participant_sid"] = "PA_reconnected"
        cache.set(f"collab:binding:{self.b_student2}", json.dumps(record), timeout=600)
        res = self.start(t)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "participant_disconnected")

    def test_leaving_the_page_fails_the_attempt(self):
        t = self.started()["transfer"]
        res = self.c_student2.delete(
            f"{BASE}/bindings/{self.b_student2}/", HTTP_ORIGIN=ORIGIN,
            HTTP_X_CSRFTOKEN=self.csrf(self.c_student2),
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(res.status_code, 204, res.content)
        row = FileTransfer.objects.get(id=t["id"])
        self.assertEqual((row.state, row.reason), ("failed", "disconnected"))

    def test_a_sid_change_heartbeat_fails_the_attempt(self):
        t = self.accept(self.offer())
        res = self.call(self.c_student, f"/bindings/{self.b_student}/heartbeat/",
                        {"participant_sid": "PA_new"})
        self.assertEqual(res.status_code, 409)
        row = FileTransfer.objects.get(id=t["id"])
        self.assertEqual((row.state, row.reason), ("failed", "disconnected"))


class ConcurrencyTests(TransferTestBase):

    def test_a_person_has_two_slots_sending_and_receiving_combined(self):
        self.started()
        # student2 now sends to student: their second slot each.
        t2 = self.offer(client=self.c_student2, sender_binding=self.b_student2,
                        recipient_binding=self.b_student)
        t2 = self.accept(t2, client=self.c_student)
        self.assertEqual(self.start(t2, client=self.c_student2).status_code, 200)
        # A third, to the host, is refused for student (two in flight).
        t3 = self.accept(self.offer(recipient_binding=self.b_host), client=self.c_host)
        res = self.start(t3)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "busy")
        self.assertEqual(self.state(t3), "accepted")

    def test_a_room_has_five_slots(self):
        others = []
        from accounts.models import User
        for i in range(10):
            u = User.objects.create_user(username=f"rc17u{i}", email=f"rc17u{i}@t.test",
                                         password="x")
            GroupSessionParticipant.objects.create(session=self.session, user=u)
            others.append((u, self.store_binding(u), self.client_for(u)))
        pairs = [(others[i], others[i + 5]) for i in range(5)]
        for (su, sb, sc), (ru, rb, rc) in pairs:
            t = self.accept(self.offer(client=sc, sender_binding=sb, recipient_binding=rb),
                            client=rc)
            self.assertEqual(self.start(t, client=sc).status_code, 200)
        t = self.accept(self.offer())
        res = self.start(t)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "room_busy")

    def test_a_finished_transfer_frees_its_slots(self):
        a = self.started()["transfer"]
        self.receipt(a)
        b = self.started(name="two.pdf")["transfer"]
        c = self.offer(name="three.pdf")
        c = self.accept(c)
        self.assertEqual(self.start(c).status_code, 200)
        self.assertEqual(self.state(b), "sending")


class LimitsAndInputTests(TransferTestBase):

    def test_ten_megabytes_is_allowed_and_one_byte_more_is_413(self):
        self.offer(size_bytes=10 * 1024 * 1024)
        res = self.call(self.c_student, "/transfers/",
                        self.offer_body(size_bytes=10 * 1024 * 1024 + 1))
        self.assertEqual(res.status_code, 413)
        self.assertEqual(res.json()["code"], "too_large")

    def test_durable_mode_is_not_available_yet(self):
        res = self.call(self.c_student, "/transfers/", self.offer_body(mode="durable"))
        self.assertEqual(res.status_code, 422)

    def test_malformed_fields_are_400(self):
        for over in ({"sha256": "xyz"}, {"size_bytes": 0}, {"size_bytes": "12"},
                     {"size_bytes": True}, {"name": ""}, {"mime": "not a mime"},
                     {"mode": "carrier-pigeon"}):
            res = self.call(self.c_student, "/transfers/", self.offer_body(**over))
            self.assertEqual(res.status_code, 400, over)

    def test_the_sixth_offer_in_a_minute_is_rate_limited(self):
        for i in range(5):
            self.offer(name=f"f{i}.pdf")
        res = self.call(self.c_student, "/transfers/", self.offer_body(name="f5.pdf"))
        self.assertEqual(res.status_code, 429)

    def test_idempotent_replay_and_changed_body(self):
        key = str(uuid.uuid4())
        a = self.call(self.c_student, "/transfers/", self.offer_body(), idem=key)
        b = self.call(self.c_student, "/transfers/", self.offer_body(), idem=key)
        self.assertEqual(a.json()["id"], b.json()["id"])
        self.assertEqual(FileTransfer.objects.count(), 1)
        c = self.call(self.c_student, "/transfers/", self.offer_body(name="x.pdf"), idem=key)
        self.assertEqual(c.status_code, 409)

    def test_with_the_feature_off_nobody_can_offer(self):
        GlobalSettings.objects.update(collaboration_transfers_enabled=False)
        res = self.call(self.c_student, "/transfers/", self.offer_body())
        self.assertEqual(res.status_code, 404)

    def test_the_audit_trail_never_holds_the_file_name(self):
        t = self.started(name="secret-plans.pdf")["transfer"]
        self.receipt(t)
        rows = CollaborationAuditEvent.objects.filter(resource_type="transfer")
        self.assertEqual(sorted(rows.values_list("event_type", flat=True)),
                         ["transfer.accepted", "transfer.offered",
                          "transfer.received", "transfer.started"])
        for row in rows:
            self.assertNotIn("secret-plans", json.dumps(row.metadata))


class NoRoleLimitsTests(TransferTestBase):
    """The owner's decision: anyone in the room may send to anyone."""

    def test_a_student_can_send_to_the_teacher_and_back(self):
        self.offer(recipient_binding=self.b_host)
        self.offer(client=self.c_host, sender_binding=self.b_host,
                   recipient_binding=self.b_student)

    def test_students_can_send_to_each_other_in_a_scheduled_class(self):
        """Control is teacher-initiated in a scheduled class; files are not."""
        GroupSession.objects.filter(id=self.session.id).update(session_type="scheduled")
        self.offer()

    def test_a_room_that_may_be_recorded_does_not_block_files(self):
        with mock.patch("sessions_app.collaboration.policy.session_policy",
                        return_value={"recording": "unknown", "broadcast": True}):
            self.offer()


class WarningNotBlockTests(TransferTestBase):
    """Risky types are allowed through, with a warning the recipient reads."""

    def test_an_executable_is_offered_with_a_warning(self):
        t = self.offer(name="setup.exe", mime="application/x-msdownload")
        self.assertEqual(t["warning"]["kind"], "executable")
        got = self.get(self.c_student2, f"/transfers/{t['id']}/").json()
        self.assertEqual(got["warning"]["kind"], "executable")

    def test_a_hidden_double_extension_is_caught(self):
        t = self.offer(name="report.pdf.exe", mime="application/pdf")
        self.assertEqual(t["warning"]["kind"], "executable")

    def test_kinds(self):
        cases = {"budget.xlsm": "macro", "photos.zip": "archive",
                 "page.html": "active", "logo.svg": "active", "run.ps1": "executable",
                 "app.apk": "executable", "notes.txt": None, "script.py": None}
        for name, kind in cases.items():
            w = xfer.warning_for(xfer.sanitize_name(name), "")
            self.assertEqual(w and w["kind"], kind, name)

    def test_a_type_that_contradicts_the_name_is_flagged(self):
        w = xfer.warning_for("photo.png", "application/x-sh")
        self.assertEqual(w["kind"], "executable")
        w = xfer.warning_for("photo.png", "text/plain")
        self.assertEqual(w["kind"], "type_mismatch")


class WindowsSafeNameTests(TransferTestBase):
    """Names the recipient approves must be the names Windows will save."""

    def check(self, raw, expected):
        self.assertEqual(xfer.sanitize_name(raw), expected, repr(raw))

    def test_paths_of_either_kind_are_reduced_to_the_basename(self):
        self.check("..\\..\\Windows\\System32\\evil.dll", "evil.dll")
        self.check("../../etc/passwd", "passwd")
        self.check("C:\\Users\\me\\Desktop\\notes.pdf", "notes.pdf")

    def test_reserved_device_names_are_prefixed(self):
        self.check("CON", "_CON")
        self.check("con.txt", "_con.txt")
        self.check("LPT1.pdf", "_LPT1.pdf")
        self.check("nul.tar.gz", "_nul.tar.gz")
        self.check("console.txt", "console.txt")

    def test_forbidden_characters_and_trailing_dots(self):
        self.check('a<b>c:d"e|f?g*.txt', "a_b_c_d_e_f_g_.txt")
        self.check("report.pdf. . .", "report.pdf")

    def test_bidi_and_control_characters_are_removed(self):
        self.check("invoice\u202etxt.exe", "invoicetxt.exe")
        self.check("a\x00b\x07c.txt", "abc.txt")

    def test_long_names_keep_their_extension(self):
        name = xfer.sanitize_name("é" * 300 + ".pdf")
        self.assertTrue(name.endswith(".pdf"))
        self.assertLessEqual(len(name.encode("utf-8")), 255)

    def test_nothing_left_becomes_file(self):
        self.check("...", "file")
        self.check("/", "file")


class ControlConflictTests(GrantRouteBase):
    """File bytes and control input share one reliable channel."""

    def setUp(self):
        super().setUp()
        GlobalSettings.objects.update(collaboration_transfers_enabled=True)
        # GrantRouteBase's controller (student) binding + a binding for the
        # target (student2), in the same room.
        self.target_binding = str(uuid.uuid4())
        self._store_binding(self.target_binding, self.student2)
        self.sender = Principal(user=self.student, auth_sid="sess-1",
                                context="learner", profile_id="p1")
        self.recipient = Principal(user=self.student2, auth_sid="sess-1",
                                   context="learner", profile_id="p1")

    def _accepted(self):
        t = xfer.offer(principal=self.sender, sender_binding_id=self.controller_binding,
                       recipient_binding_id=self.target_binding, name="a.pdf",
                       size_bytes=10, mime="", sha256=SHA, mode="realtime")
        return xfer.decide(t.id, principal=self.recipient, accept=True,
                           expected_version=t.version)

    def _approve(self):
        grant_svc.decide(self.grant.public_id, principal=self.recipient, allow=True,
                         capabilities=["pointer.move"], expected_version=self.grant.version)

    def test_start_is_refused_while_control_is_approved(self):
        t = self._accepted()
        self._approve()
        with self.assertRaises(xfer.TransferError) as cm:
            xfer.start(t.id, principal=self.sender, expected_version=t.version)
        self.assertEqual(cm.exception.code, "control_active")

    def test_approving_control_cancels_a_running_stream(self):
        t = self._accepted()
        t, _ = xfer.start(t.id, principal=self.sender, expected_version=t.version)
        with self.captureOnCommitCallbacks(execute=True):
            self._approve()
        t.refresh_from_db()
        self.assertEqual((t.state, t.reason), ("cancelled", "control_started"))

    def test_a_stream_between_other_people_is_left_alone(self):
        b_host = str(uuid.uuid4())
        self._store_binding(b_host, self.host)
        host = Principal(user=self.host, auth_sid="sess-1", context="learner",
                         profile_id="p1")
        b_out = str(uuid.uuid4())
        GroupSessionParticipant.objects.create(session=self.session, user=self.outsider)
        self._store_binding(b_out, self.outsider)
        outsider = Principal(user=self.outsider, auth_sid="sess-1", context="learner",
                             profile_id="p1")
        t = xfer.offer(principal=host, sender_binding_id=b_host, recipient_binding_id=b_out,
                       name="a.pdf", size_bytes=10, mime="", sha256=SHA, mode="realtime")
        t = xfer.decide(t.id, principal=outsider, accept=True, expected_version=t.version)
        t, _ = xfer.start(t.id, principal=host, expected_version=t.version)
        with self.captureOnCommitCallbacks(execute=True):
            self._approve()
        t.refresh_from_db()
        self.assertEqual(t.state, "sending")

    def test_after_control_ends_files_can_start_again(self):
        t = self._accepted()
        self._approve()
        grant_svc.terminate(self.grant.public_id, reason="user_stop", actor_user=self.student2)
        t, stream = xfer.start(t.id, principal=self.sender, expected_version=t.version)
        self.assertEqual(t.state, "sending")
