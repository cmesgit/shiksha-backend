"""A ready share rides out a short API outage on the owner's side.

A share whose heartbeats stop lapses at READY_TTL_SECONDS for everyone else, exactly as
before. Its own companion may revive it for HOST_RECONNECT_GRACE_SECONDS more, and only
if nothing about the capture changed. The owner can still close it while it is lapsed,
so a Stop pressed during the outage is not undone when the companion comes back.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from sessions_app.collaboration import host_bindings as hb

T0 = 1_000_000.0


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                       "LOCATION": "host-binding-reconnect"}})
class ReconnectGraceTests(TestCase):

    def setUp(self):
        cache.clear()
        self.device = SimpleNamespace(id=uuid.uuid4())
        self.hb_id = str(uuid.uuid4())
        self.record = {
            "host_binding_id": self.hb_id,
            "state": hb.STATE_READY,
            "device_id": str(self.device.id),
            "owner_user_id": "owner",
            "room_name": "room-1",
            "participant_sid": "PA_1",
            "capture": {"track_sid": "TR_1", "capture_generation": 3},
            "capture_generation": 3,
            "heartbeat_at": T0,
        }
        # The real store TTL, so the record survives the grace window in the cache.
        cache.set(hb._key(self.hb_id), __import__("json").dumps(self.record),
                  timeout=hb.READY_TTL_SECONDS + hb.HOST_RECONNECT_GRACE_SECONDS)
        self.clock = mock.patch.object(hb.time, "time", return_value=T0)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def at(self, seconds_after_last_heartbeat):
        self.now.return_value = T0 + seconds_after_last_heartbeat

    def beat(self, **overrides):
        args = {"participant_sid": "PA_1", "track_sid": "TR_1", "capture_generation": 3}
        args.update(overrides)
        return hb.heartbeat(self.hb_id, device=self.device, **args)

    def test_a_fresh_share_is_visible(self):
        self.at(2)
        self.assertIsNotNone(hb.get(self.hb_id))

    def test_a_silent_share_lapses_for_everyone_at_the_usual_ttl(self):
        self.at(hb.READY_TTL_SECONDS + 1)
        self.assertIsNone(hb.get(self.hb_id), "listing, requests and identity checks see it gone")
        self.assertIsNotNone(hb.get(self.hb_id, include_lapsed=True), "but the record is kept")

    def test_its_own_companion_revives_it_within_the_grace(self):
        self.at(20)
        record = self.beat()
        self.assertEqual(record["state"], hb.STATE_READY)
        self.assertIsNotNone(hb.get(self.hb_id), "visible again after the revival")

    def test_a_revival_with_a_changed_capture_fails_the_share(self):
        self.at(20)
        with self.assertRaises(hb.HostBindingError) as caught:
            self.beat(track_sid="TR_other")
        self.assertEqual(caught.exception.code, "capture_changed")
        self.assertEqual(hb.get(self.hb_id, include_lapsed=True)["state"], hb.STATE_FAILED)

    def test_another_device_cannot_revive_it(self):
        self.at(20)
        with self.assertRaises(hb.HostBindingError) as caught:
            hb.heartbeat(self.hb_id, device=SimpleNamespace(id=uuid.uuid4()),
                         participant_sid="PA_1", track_sid="TR_1", capture_generation=3)
        self.assertEqual(caught.exception.status, 404)

    def test_an_owner_stop_during_the_outage_is_not_undone(self):
        self.at(15)
        with mock.patch("sessions_app.collaboration.grants.terminate_for_binding"):
            hb.close(self.hb_id, device=self.device, reason="local_stop")
        self.at(20)
        with self.assertRaises(hb.HostBindingError) as caught:
            self.beat()
        self.assertEqual(caught.exception.status, 409, "the companion learns the share is closed")

    def test_after_the_grace_the_share_is_gone(self):
        cache.delete(hb._key(self.hb_id))  # what the store TTL does at 6 + 30 s
        self.at(hb.READY_TTL_SECONDS + hb.HOST_RECONNECT_GRACE_SECONDS + 1)
        with self.assertRaises(hb.HostBindingError) as caught:
            self.beat()
        self.assertEqual(caught.exception.status, 404)

    def test_ready_writes_keep_the_record_through_the_grace(self):
        with mock.patch.object(hb, "_write") as write:
            self.at(1)
            self.beat()
        self.assertEqual(write.call_args.args[2], hb.READY_TTL_SECONDS + hb.HOST_RECONNECT_GRACE_SECONDS)
