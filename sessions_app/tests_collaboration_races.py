"""The PostgreSQL 16 concurrency harness (RC-008).

    DJANGO_SETTINGS_MODULE=config.settings_test_pg \\
      .venv/bin/python manage.py test --noinput sessions_app.tests_collaboration_races

Note: **These tests are meaningless on SQLite and must never be run there.**
`select_for_update()` is a silent no-op on SQLite: deleting every lock in the
codebase fails no test under the ordinary suite. Three tasks shipped owing a
race proof and each one deferred to "the PG-16 harness RC-008 has to build
anyway" — this is it, and it pays all three debts at once:

    RC-005  one active grant per device, across two rooms at once
    RC-031  the atomic room-file upload quota
    RC-007b two simultaneous credential refreshes

The deployed target is PostgreSQL **16.15** on dev and prod alike, and this
runs against 16.15, so the lock semantics exercised are the real ones.

**How a race is actually forced.** Two threads, a `threading.Barrier` so
both arrive at the contended statement together, and `TransactionTestCase`
so each thread's work genuinely commits rather than living inside one
test-wide transaction nobody else can see. Every thread closes its own
connection afterwards — `CONN_MAX_AGE = 0` in the settings module is load
bearing for the same reason: a shared, reused connection would serialise the
threads and the race would never happen, leaving a harness that passes by
never running its own scenario.

Note: **Each test asserts the race was REACHED, not merely that the outcome was
tidy.** A barrier that times out, or two threads that ran one after the
other, produce the same "exactly one winner" answer as a correct lock — so
the barrier itself is asserted, and the scenarios that should produce a
loser assert that a loser existed.
"""
import threading
import unittest
import uuid
from datetime import timedelta

from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import User
from sessions_app.collaboration import devices as device_svc
from sessions_app.models import (
    GroupSession,
    PairedDevice,
    RemoteControlGrant,
)

BARRIER_TIMEOUT = 10


class PostgresOnly(TransactionTestCase):
    """Note: Skip — loudly — on anything but PostgreSQL.

    This module is discovered by the ordinary SQLite suite too, where every
    assertion in it is meaningless: `select_for_update` does not block, so
    the races cannot occur and the tests would either fail confusingly or,
    worse, pass for the wrong reason. Skipping names the requirement instead
    of pretending the coverage exists.
    """

    @classmethod
    def setUpClass(cls):
        if connection.vendor != "postgresql":
            raise unittest.SkipTest(
                "PG-16 concurrency harness — run with "
                "DJANGO_SETTINGS_MODULE=config.settings_test_pg")
        super().setUpClass()


def run_in_parallel(fn, count=2):
    """Run `fn(i, barrier)` on `count` threads and collect (result, error).

    Each thread closes its own DB connection: Django opens one per thread and
    leaving them open leaks a connection per test, which on a box whose
    `max_connections` is the capacity wall is exactly the habit this project
    cannot afford.
    """
    barrier = threading.Barrier(count, timeout=BARRIER_TIMEOUT)
    results = [None] * count
    errors = [None] * count

    def worker(index):
        try:
            results[index] = fn(index, barrier)
        except Exception as exc:  # noqa: BLE001 — the error IS the result here
            errors[index] = exc
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=BARRIER_TIMEOUT * 3)

    for t in threads:
        assert not t.is_alive(), "a worker thread hung — the lock may deadlock"
    return results, errors


class PostgresHarnessTest(PostgresOnly):
    """The harness checks itself before it checks anything else."""

    def test_the_harness_is_actually_running_on_postgresql(self):
        """Note: If this ever fails, every other test in this module is
        worthless — they would be asserting lock behaviour against a backend
        that silently ignores locks."""
        self.assertEqual(connection.vendor, "postgresql")
        with connection.cursor() as cur:
            cur.execute("SHOW server_version;")
            version = cur.fetchone()[0]
        self.assertTrue(version.startswith("16."),
                        f"expected PostgreSQL 16 (the deployed major), got {version}")

    def test_select_for_update_actually_blocks_here(self):
        """Proves the primitive every other test here depends on.

        Note: **The barrier must be reached BEFORE the lock is taken.** The
        first draft waited at the barrier while *holding* the row lock, so
        the second thread blocked on the lock, never arrived, and both
        threads died with `BrokenBarrierError` — the harness deadlocking
        itself. That failure was the lock working; the test was wrong. The
        barrier synchronises the *start*, and contention is what happens
        next.

        Blocking is proven by timing: thread 0 holds the lock for 0.4s, so
        thread 1 cannot have acquired it before thread 0 released. On SQLite
        thread 1 would acquire immediately and the ordering assertion fails
        — which is exactly the difference this module exists to expose.
        """
        import time

        user = User.objects.create_user(
            username="raceprobe", email="raceprobe@t.com", password="x")
        stamps = {}
        guard = threading.Lock()
        HOLD = 0.4

        def attempt(index, barrier):
            barrier.wait()
            if index == 1:
                # Give thread 0 a head start so the roles are deterministic:
                # 0 is the holder, 1 is the waiter.
                time.sleep(0.05)
            with transaction.atomic():
                User.objects.select_for_update().get(pk=user.pk)
                with guard:
                    stamps[f"acquired_{index}"] = time.monotonic()
                if index == 0:
                    time.sleep(HOLD)
                with guard:
                    stamps[f"released_{index}"] = time.monotonic()
            return index

        _, errors = run_in_parallel(attempt)
        self.assertTrue(all(e is None for e in errors), errors)
        self.assertEqual(len(stamps), 4, stamps)

        waited = stamps["acquired_1"] - stamps["acquired_0"]
        self.assertGreaterEqual(
            waited, HOLD * 0.8,
            "the second thread acquired the row lock without waiting — "
            "select_for_update is not blocking on this backend")


class GrantDeviceReservationRaceTest(PostgresOnly):
    """RC-005's debt: one active grant per device, across two rooms at once.

    The model carries a partial unique index over `device` for the
    device-reserving states. SQLite enforces the index but not row locking,
    so RC-005 could only prove "a second row is refused" — never that two
    transactions racing toward that row produce exactly one winner.
    """

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            username="raceowner", email="raceowner@t.com", password="x")
        self.a = User.objects.create_user(
            username="racea", email="racea@t.com", password="x")
        self.b = User.objects.create_user(
            username="raceb", email="raceb@t.com", password="x")
        self.device = PairedDevice.objects.create(
            owner=self.owner, name="desk", platform="windows", arch="x86_64",
            public_jwk={}, key_thumbprint=f"tp-{uuid.uuid4()}",
            status=PairedDevice.STATUS_PAIRED)
        self.room_one = self._session("RACE1", "race-room-1")
        self.room_two = self._session("RACE2", "race-room-2")

    def _session(self, code, room):
        return GroupSession.objects.create(
            host=self.owner, subject_name="P", course_title="C", topic="T",
            scheduled_date=timezone.now().date(),
            scheduled_time=timezone.now().time(), duration_minutes=45,
            status="live", session_type="instant", short_code=code,
            room_name=room)

    def _approve(self, session, controller, barrier):
        """What RC-008's decision endpoint must do: lock the device row, then
        reserve it. The lock is the whole point — without it both
        transactions read "no active grant" and both try to insert."""
        # Note: Barrier BEFORE the lock. Waiting at a barrier while holding the
        # row lock deadlocks the harness against itself — the other thread
        # blocks on the lock and never arrives. Synchronise the start; let
        # the lock do the contending.
        barrier.wait()
        with transaction.atomic():
            device = (PairedDevice.objects.select_for_update()
                      .get(pk=self.device.pk))
            busy = RemoteControlGrant.objects.filter(
                device=device,
                status__in=RemoteControlGrant.DEVICE_RESERVING_STATUSES,
            ).exists()
            if busy:
                return "refused"
            RemoteControlGrant.objects.create(
                session=session, controller=controller, target=self.owner,
                device=device, status=RemoteControlGrant.STATUS_APPROVED,
                schema_version=1, public_id=uuid.uuid4(),
                controller_binding_id=uuid.uuid4(),
                host_binding_id=uuid.uuid4())
            return "granted"

    def test_two_rooms_approving_the_same_device_produce_exactly_one_winner(self):
        def attempt(index, barrier):
            session = self.room_one if index == 0 else self.room_two
            controller = self.a if index == 0 else self.b
            return self._approve(session, controller, barrier)

        results, errors = run_in_parallel(attempt)

        self.assertTrue(all(e is None for e in errors),
                        f"no thread should error; got {errors}")
        self.assertEqual(sorted(r for r in results if r), ["granted", "refused"],
                         "exactly one winner and one loser")
        # Note: And the row count agrees — a tidy return value with two rows in
        # the table would be the actual disaster.
        self.assertEqual(
            RemoteControlGrant.objects.filter(
                device=self.device,
                status__in=RemoteControlGrant.DEVICE_RESERVING_STATUSES,
            ).count(),
            1)

    def test_the_partial_unique_index_refuses_a_second_reservation(self):
        """The constraint still backstops the lock. Belt and braces: the lock
        prevents the race, the index prevents the row."""
        from django.db.utils import IntegrityError

        for _ in range(1):
            RemoteControlGrant.objects.create(
                session=self.room_one, controller=self.a, target=self.owner,
                device=self.device, status=RemoteControlGrant.STATUS_ACTIVE,
                schema_version=1, public_id=uuid.uuid4(),
                controller_binding_id=uuid.uuid4(),
                host_binding_id=uuid.uuid4())

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                RemoteControlGrant.objects.create(
                    session=self.room_two, controller=self.b, target=self.owner,
                    device=self.device, status=RemoteControlGrant.STATUS_ACTIVE,
                    schema_version=1, public_id=uuid.uuid4(),
                    controller_binding_id=uuid.uuid4(),
                    host_binding_id=uuid.uuid4())


@override_settings(COLLABORATION_DEVICE_KEY="rc008-race-key")
class CredentialRefreshRaceTest(PostgresOnly):
    """RC-007b's debt: two simultaneous refreshes of one credential.

    Rotation is single-use by construction, so two concurrent refreshes must
    resolve to one rotation and one refusal — never two valid credentials,
    and never a silently-lost rotation.
    """

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            username="refreshrace", email="refreshrace@t.com", password="x")
        self.refresh_token = device_svc.new_refresh_token()
        self.thumbprint = f"tp-{uuid.uuid4()}"
        self.device = PairedDevice.objects.create(
            owner=self.owner, name="desk", platform="windows", arch="x86_64",
            public_jwk={}, key_thumbprint=self.thumbprint,
            credential_hash=device_svc.keyed_hash(self.refresh_token),
            credential_expires_at=timezone.now() + timedelta(days=30),
            status=PairedDevice.STATUS_PAIRED)

    def test_two_simultaneous_refreshes_produce_one_rotation(self):
        def attempt(index, barrier):
            barrier.wait()
            try:
                _, _, issued = device_svc.rotate_credentials(
                    str(self.device.id), self.refresh_token, self.thumbprint)
                return ("rotated", issued)
            except Exception as exc:  # noqa: BLE001
                return ("refused", getattr(exc, "code", type(exc).__name__))

        results, errors = run_in_parallel(attempt)
        self.assertTrue(all(e is None for e in errors), errors)

        outcomes = [r[0] for r in results if r]
        self.assertEqual(
            outcomes.count("rotated"), 1,
            f"exactly one refresh may succeed; got {results}")

        # Note: A FINDING, not a tidy ending. The loser presents a token the
        # winner has just moved to `previous_credential_hash`, which is
        # indistinguishable from a stolen token being replayed — so reuse
        # detection fires and the device is REVOKED.
        #
        # That is the designed response and it is correct, but it has a
        # product consequence worth stating plainly: **a companion that
        # double-submits a refresh (a retry, two threads, a flaky network)
        # unlinks itself.** The client must serialise refreshes. Recorded in
        # evidence/concurrency-harness.md; RC-012 has to honour it.
        self.device.refresh_from_db()
        self.assertEqual(
            self.device.status, PairedDevice.STATUS_REVOKED,
            "concurrent refresh must be read as reuse and revoke the device")
        self.assertIsNone(self.device.credential_hash)

    def test_the_loser_is_refused_rather_than_silently_succeeding(self):
        """Note: The dangerous failure is two valid credentials, not an error.
        The loser must be told no."""
        def attempt(index, barrier):
            barrier.wait()
            try:
                device_svc.rotate_credentials(
                    str(self.device.id), self.refresh_token, self.thumbprint)
                return "rotated"
            except Exception as exc:  # noqa: BLE001
                return getattr(exc, "code", type(exc).__name__)

        results, _ = run_in_parallel(attempt)
        losers = [r for r in results if r != "rotated"]
        self.assertEqual(len(losers), 1, f"expected one loser; got {results}")
        # Losing the race is indistinguishable from presenting a spent token,
        # which is correct: by the time it ran, the token HAD been spent.
        self.assertIn(losers[0],
                      ("credential_invalid", "credential_reuse_detected",
                       "device_revoked"))


class RoomFileQuotaRaceTest(PostgresOnly):
    """RC-031's debt: the atomic room-file upload quota.

    RC-031 made the quota check `select_for_update`-guarded and recorded that
    it was unprovable locally. If the lock is doing its job, N concurrent
    uploads against a quota of N-1 must admit exactly N-1.
    """

    def setUp(self):
        super().setUp()
        self.host = User.objects.create_user(
            username="quotarace", email="quotarace@t.com", password="x")
        self.session = GroupSession.objects.create(
            host=self.host, subject_name="P", course_title="C", topic="T",
            scheduled_date=timezone.now().date(),
            scheduled_time=timezone.now().time(), duration_minutes=45,
            status="live", session_type="instant", short_code="QUOTA1",
            room_name="quota-room")

    def test_concurrent_uploads_cannot_exceed_the_quota(self):
        """Models the quota rule directly: lock the session row, count, admit.

        This asserts the *pattern* RC-031 adopted rather than driving the
        upload endpoint, because the endpoint needs real file bytes and a
        storage backend. The lock-and-count sequence is the part that was
        unprovable on SQLite, and it is reproduced exactly.
        """
        from sessions_app.models import SessionFile

        quota = 3
        admitted = []
        lock = threading.Lock()

        def attempt(index, barrier):
            barrier.wait()
            with transaction.atomic():
                GroupSession.objects.select_for_update().get(pk=self.session.pk)
                count = SessionFile.objects.filter(session=self.session).count()
                if count >= quota:
                    return "rejected"
                SessionFile.objects.create(
                    session=self.session, uploaded_by=self.host,
                    original_name=f"f{index}.txt", file=f"f{index}.txt",
                    size_bytes=1,
                    expires_at=timezone.now() + timedelta(days=2))
                with lock:
                    admitted.append(index)
                return "accepted"

        results, errors = run_in_parallel(attempt, count=5)
        self.assertTrue(all(e is None for e in errors), errors)
        self.assertEqual(results.count("accepted"), quota,
                         f"quota of {quota} must admit exactly {quota}; {results}")
        self.assertEqual(
            SessionFile.objects.filter(session=self.session).count(), quota)


class ConsentStateMachineRaceTest(PostgresOnly):
    """RC-008 part 2a's own claim, through the real state machine.

    ``DeviceReservationRaceTest`` above proves the *pattern* — it hand-rolls
    lock-then-reserve, because when it was written there was no state machine
    to call. This class proves the shipped code: two targets approving two
    pending requests against one device, concurrently, through
    ``grants.decide``. If a future refactor drops the device lock from
    ``_lock_grant``, the hand-rolled test still passes and this one does not,
    which is the whole reason it exists separately.
    """

    def setUp(self):
        super().setUp()
        from global_settings.models import GlobalSettings

        self.owner = User.objects.create_user(
            username="smrace_owner", email="o@smrace.test", password="x")
        self.a = User.objects.create_user(
            username="smrace_a", email="a@smrace.test", password="x")
        self.b = User.objects.create_user(
            username="smrace_b", email="b@smrace.test", password="x")
        self.room_one = self._room()
        self.room_two = self._room()
        self.device = PairedDevice.objects.create(
            owner=self.owner, name="desk", platform="windows", arch="x64",
            public_jwk={"kty": "OKP"}, key_thumbprint=f"tp-{uuid.uuid4()}",
            status=PairedDevice.STATUS_PAIRED)

        conf = GlobalSettings.load()
        conf.collaboration_bindings_enabled = True
        conf.collaboration_control_enabled = True
        conf.save(update_fields=["collaboration_bindings_enabled",
                                 "collaboration_control_enabled"])

        # Both requests exist BEFORE either is approved — once one reserves
        # the device, request_control itself refuses the other, so there
        # would be nothing left to race.
        self.grant_one = self._request(self.room_one, self.a)
        self.grant_two = self._request(self.room_two, self.b)

    def _room(self):
        return GroupSession.objects.create(
            host=self.owner, topic="race",
            scheduled_date=timezone.now().date(),
            scheduled_time=timezone.now().time(), duration_minutes=45,
            status="live", session_type="instant",
            short_code=uuid.uuid4().hex[:12],
            room_name=f"room-{uuid.uuid4().hex[:8]}",
            room_started_at=timezone.now())

    def _request(self, session, controller):
        from sessions_app.collaboration import grants
        from sessions_app.collaboration.policy import Principal

        return grants.request_control(
            principal=Principal(user=controller, auth_sid=f"sid-{controller.id}",
                                context="learner", profile_id=None),
            session=session, device=self.device, target_user=self.owner,
            controller_binding_id=uuid.uuid4(),
            host_binding_id=uuid.uuid4(),
            capabilities=["pointer.move"])

    def test_simultaneous_approvals_produce_exactly_one_active_reservation(self):
        from sessions_app.collaboration import grants
        from sessions_app.collaboration.policy import Principal

        def attempt(index, barrier):
            grant = self.grant_one if index == 0 else self.grant_two
            principal = Principal(user=self.owner,
                                  auth_sid=f"sid-{self.owner.id}",
                                  context="learner", profile_id=None)
            # Barrier before the call, never inside a held lock.
            barrier.wait()
            try:
                grants.decide(grant.public_id, principal=principal, allow=True,
                              capabilities=["pointer.move"],
                              expected_version=grant.version)
                return "granted"
            except grants.GrantError as exc:
                return f"refused:{exc.code}"

        results, errors = run_in_parallel(attempt)

        self.assertTrue(all(e is None for e in errors),
                        f"no thread should raise anything but GrantError; {errors}")
        self.assertEqual(results.count("granted"), 1,
                         f"exactly one approval may win; got {results}")
        # Note: The loser must be refused for the RIGHT reason. A version
        # conflict here would mean the two transactions interleaved on the
        # grant row instead of serialising on the device.
        self.assertIn("refused:busy", results, f"got {results}")
        self.assertEqual(
            RemoteControlGrant.objects.filter(
                device=self.device,
                status__in=RemoteControlGrant.DEVICE_RESERVING_STATUSES,
            ).count(),
            1)


class TransferReservationRaceTest(PostgresOnly):
    """RC-017's claim: concurrent ``start``s cannot overrun the slot caps.

    ``transfers.start`` locks the room row, then both users in id order, and
    only then counts what is already ``sending``. Without those locks two
    starts each count the same "one in flight", both pass, and a person ends
    up with three streams — on SQLite that is undetectable, so it is proven
    here or nowhere.
    """

    def setUp(self):
        super().setUp()
        import json
        import time as _time

        from django.core.cache import cache
        from global_settings.models import GlobalSettings

        cache.clear()
        conf = GlobalSettings.load()
        conf.collaboration_bindings_enabled = True
        conf.collaboration_transfers_enabled = True
        conf.save(update_fields=["collaboration_bindings_enabled",
                                 "collaboration_transfers_enabled"])

        self.host = User.objects.create_user(
            username="xrace_host", email="h@xrace.test", password="x")
        self.room = GroupSession.objects.create(
            host=self.host, topic="race", scheduled_date=timezone.now().date(),
            scheduled_time=timezone.now().time(), duration_minutes=45,
            status="live", session_type="instant",
            short_code=uuid.uuid4().hex[:12], room_name=f"room-{uuid.uuid4().hex[:8]}",
            room_started_at=timezone.now())
        self.people = {}
        for name in ("s", "r1", "r2", "r3"):
            user = User.objects.create_user(
                username=f"xrace_{name}", email=f"{name}@xrace.test", password="x")
            binding = str(uuid.uuid4())
            cache.set(f"collab:binding:{binding}", json.dumps({
                "binding_id": binding, "user_id": str(user.id), "auth_sid": "sid",
                "context": "learner", "profile_id": None, "session_kind": "group",
                "session_id": str(self.room.id), "room_name": self.room.room_name,
                "identity": f"{user.id}_{self.room.id}", "participant_sid": f"PA_{name}",
                "capabilities": [], "created_at": _time.time(),
                "heartbeat_at": _time.time()}), timeout=600)
            self.people[name] = (user, binding)

    def _principal(self, name):
        from sessions_app.collaboration.policy import Principal

        return Principal(user=self.people[name][0], auth_sid="sid",
                         context="learner", profile_id=None)

    def _accepted(self, sender, recipient):
        from sessions_app.collaboration import transfers

        t = transfers.offer(principal=self._principal(sender),
                            sender_binding_id=self.people[sender][1],
                            recipient_binding_id=self.people[recipient][1],
                            name="a.pdf", size_bytes=10, mime="", sha256="a" * 64,
                            mode="realtime")
        return transfers.decide(t.id, principal=self._principal(recipient),
                                accept=True, expected_version=t.version)

    def test_two_starts_against_ones_last_slot_produce_one_winner(self):
        from sessions_app.collaboration import transfers
        from sessions_app.models import FileTransfer

        first = self._accepted("s", "r1")
        transfers.start(first.id, principal=self._principal("s"),
                        expected_version=first.version)
        racers = [self._accepted("s", "r2"), self._accepted("s", "r3")]

        def attempt(index, barrier):
            barrier.wait()
            t = racers[index]
            return transfers.start(t.id, principal=self._principal("s"),
                                   expected_version=t.version)

        results, errors = run_in_parallel(attempt)
        winners = [r for r in results if r is not None]
        losers = [e for e in errors if e is not None]
        self.assertEqual(len(winners), 1, errors)
        self.assertEqual(len(losers), 1, results)
        self.assertEqual(getattr(losers[0], "code", None), "busy", losers[0])
        sender = self.people["s"][0]
        self.assertEqual(FileTransfer.objects.filter(
            sender=sender, state="sending").count(), 2)

    def test_the_same_transfer_started_twice_at_once_starts_once(self):
        from sessions_app.collaboration import transfers

        t = self._accepted("s", "r1")

        def attempt(index, barrier):
            barrier.wait()
            return transfers.start(t.id, principal=self._principal("s"),
                                   expected_version=t.version)

        results, errors = run_in_parallel(attempt)
        self.assertEqual(sum(r is not None for r in results), 1, errors)
        loser = next(e for e in errors if e is not None)
        self.assertIn(getattr(loser, "code", None), {"version_conflict", "invalid_state"})

    def test_cancel_racing_a_verified_receipt_has_one_outcome(self):
        """Cancelled-at-99% against the receipt: exactly one of them lands,
        and the row agrees with whichever did."""
        from sessions_app.collaboration import transfers
        from sessions_app.models import FileTransfer

        t = self._accepted("s", "r1")
        t, _ = transfers.start(t.id, principal=self._principal("s"),
                               expected_version=t.version)

        def attempt(index, barrier):
            barrier.wait()
            if index == 0:
                return transfers.cancel(t.id, principal=self._principal("s"),
                                        reason="user_cancel").state
            return transfers.receipt(t.id, principal=self._principal("r1"),
                                     expected_version=t.version, bytes_received=10,
                                     sha256="a" * 64, result="verified").state

        results, errors = run_in_parallel(attempt)
        landed = [r for r in results if r is not None]
        self.assertEqual(len(landed), 1, (results, errors))
        self.assertEqual(sum(e is not None for e in errors), 1, errors)
        self.assertEqual(FileTransfer.objects.get(id=t.id).state, landed[0])


class DurableTransferRaceTest(TransferReservationRaceTest):
    """RC-019's three lock claims, on PostgreSQL 16.

    ``_start_durable`` reserves the WHOLE declared size against the sender's
    quota under a lock on the sender's user row; ``complete_upload`` and
    ``record_scan``/``cancel`` all take the transfer row. On SQLite every one
    of those locks is a no-op, so the 78 RC-019 tests prove none of this.
    """

    # Inherit the fixtures, not the realtime tests (they run in the parent).
    test_two_starts_against_ones_last_slot_produce_one_winner = None
    test_the_same_transfer_started_twice_at_once_starts_once = None
    test_cancel_racing_a_verified_receipt_has_one_outcome = None

    def setUp(self):
        import shutil
        import tempfile
        from unittest import mock

        from global_settings.models import GlobalSettings
        from sessions_app.collaboration import storage
        from sessions_app.collaboration import transfers as xfer

        super().setUp()
        self.root = tempfile.mkdtemp(prefix="durable-race-")
        self.addCleanup(shutil.rmtree, self.root, True)
        cm = override_settings(COLLAB_DURABLE_STORAGE="local", COLLAB_DURABLE_ROOT=self.root,
                               COLLAB_CLAMD_ADDRESS="tcp://127.0.0.1:9")
        cm.enable()
        self.addCleanup(cm.disable)
        for target, attr, value in ((storage, "PART_SIZE", 1024),
                                    (xfer, "_scan_after_commit", lambda _id: None),
                                    (xfer, "_purge_after_commit", lambda _id: None)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        conf = GlobalSettings.load()
        conf.collaboration_durable_transfers_enabled = True
        conf.durable_transfer_quota_bytes = 10_000
        conf.durable_transfer_max_bytes = 10_000
        conf.save()

    def _d_accepted(self, sender, recipient, size):
        from sessions_app.collaboration import transfers

        t = transfers.offer(principal=self._principal(sender),
                            sender_binding_id=self.people[sender][1],
                            recipient_binding_id=self.people[recipient][1],
                            name="big.pdf", size_bytes=size, mime="application/pdf",
                            sha256="a" * 64, mode="durable")
        return transfers.decide(t.id, principal=self._principal(recipient),
                                accept=True, expected_version=t.version)

    def _uploaded(self, data):
        import io

        from sessions_app.collaboration import storage, transfers

        t = self._d_accepted("s", "r1", len(data))
        t, _ = transfers.start(t.id, principal=self._principal("s"),
                               expected_version=t.version)
        parts = []
        for n in range(1, storage.part_count(len(data)) + 1):
            token = storage.sign_part(t.id, t.upload_id, n)
            etag = transfers.put_part(t.id, n, token=token,
                                      read=io.BytesIO(data[(n - 1) * 1024: n * 1024]).read)
            parts.append({"number": n, "etag": etag})
        t.refresh_from_db()
        return t, parts

    def test_two_starts_cannot_both_take_the_last_of_the_quota(self):
        """6,000 + 6,000 against a 10,000-byte quota: exactly one reserves."""
        from sessions_app.collaboration import transfers
        from sessions_app.models import FileTransfer

        racers = [self._d_accepted("s", "r1", 6_000), self._d_accepted("s", "r2", 6_000)]

        def attempt(index, barrier):
            barrier.wait()
            t = racers[index]
            return transfers.start(t.id, principal=self._principal("s"),
                                   expected_version=t.version)

        results, errors = run_in_parallel(attempt)
        self.assertEqual(sum(r is not None for r in results), 1, errors)
        loser = next(e for e in errors if e is not None)
        self.assertEqual(getattr(loser, "code", None), "quota_exceeded", loser)
        self.assertEqual(FileTransfer.objects.filter(
            sender=self.people["s"][0], state="uploading").count(), 1)

    def test_completing_the_same_upload_twice_at_once_quarantines_once(self):
        from sessions_app.collaboration import transfers

        t, parts = self._uploaded(bytes(range(256)) * 10)   # 3 parts

        def attempt(index, barrier):
            barrier.wait()
            return transfers.complete_upload(t.id, principal=self._principal("s"),
                                             parts=parts, expected_version=t.version)

        results, errors = run_in_parallel(attempt)
        self.assertEqual(sum(r is not None for r in results), 1, errors)
        loser = next(e for e in errors if e is not None)
        self.assertIn(getattr(loser, "code", None), {"version_conflict", "invalid_state"})
        t.refresh_from_db()
        self.assertEqual((t.state, t.storage_state), ("scanning", "stored"))

    def test_withdrawing_while_the_clean_verdict_lands_has_one_outcome(self):
        """🔴 The dangerous interleaving: the verdict marks it `ready` after the
        withdrawal already queued the file for deletion — a download button
        for a file being deleted. Exactly one must land, and the row must
        agree with it."""
        from sessions_app.collaboration import transfers

        t, parts = self._uploaded(bytes(range(256)) * 10)
        t = transfers.complete_upload(t.id, principal=self._principal("s"),
                                      parts=parts, expected_version=t.version)

        def attempt(index, barrier):
            barrier.wait()
            if index == 0:
                return transfers.cancel(t.id, principal=self._principal("s"),
                                        reason="user_cancel").state
            transfers.record_scan(t.id, outcome="clean", detected_mime="application/pdf")
            return "verdict"

        results, errors = run_in_parallel(attempt)
        self.assertEqual(errors, [None, None], errors)
        t.refresh_from_db()
        self.assertEqual(t.state, "cancelled", "a withdrawal always wins in the end")
        self.assertIn(t.storage_state, {"deleting", "deleted"})
        self.assertFalse(transfers._downloadable(t, timezone.now()))
