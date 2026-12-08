"""How a paired device learns that its owner asked it to share, and what it is told.

Before this, nothing told the device: ``device-heartbeat/`` returned only the clock, the
minimum version and the kill switch, and every host-binding route needs the binding id
(``docs/architecture/shiksha-remote/host-binding-discovery-proposal.md``).

The properties pinned here:

* a heartbeat offers a binding **only** while it is ``awaiting_local_share``, only to the
  device it names, and never after it has lapsed, joined or closed;
* it is information, not authority: the reply carries no token and creating or reading it
  grants nothing (sharing still needs the device's own ``local_confirm``);
* the room label reaches the owner's bound device and **never** the room-wide availability
  that other participants see;
* a cache outage is "nothing pending", never a failed heartbeat (presence must survive it).
"""
import json
import time
from unittest import mock

from django.core.cache import cache

from .collaboration import host_bindings as host_store
from .models import PairedDevice
from .tests_collaboration_policy import BASE
from .tests_host_binding_routes import DISPLAY, HostBindingRouteBase

HEARTBEAT = {"app_version": "0.1.0", "protocol_min": 1, "protocol_max": 1, "status": "idle"}


class HeartbeatDiscoveryTests(HostBindingRouteBase):

    def heartbeat(self):
        res = self.device_post("/device-heartbeat/", HEARTBEAT)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def test_with_nothing_requested_the_field_is_null(self):
        self.assertIsNone(self.heartbeat()["pending_host_binding"])

    def test_an_owners_request_appears_on_the_next_heartbeat(self):
        hb = self.create_binding()
        pending = self.heartbeat()["pending_host_binding"]
        self.assertEqual(pending["id"], hb)
        self.assertEqual(pending["session"], {"kind": "group", "id": str(self.session.id)})
        self.assertEqual(pending["room_label"], (self.session.topic or "")[:120])
        self.assertIn("display_name", pending["owner"])
        self.assertTrue(pending["expires_at"].endswith("+00:00"))

    def test_the_reply_carries_no_credential_and_only_the_known_keys(self):
        self.create_binding()
        body = self.heartbeat()
        self.assertEqual(
            set(body), {"server_time", "minimum_version", "disabled", "pending_host_binding"}
        )
        text = str(body)
        for secret in ("token", "livekit", "nonce", "jwt"):
            self.assertNotIn(secret, text.lower(), secret)

    def test_once_the_device_acts_on_it_it_is_no_longer_offered(self):
        """Offering a binding the device is already joining would re-trigger the flow."""
        hb = self.create_binding()
        res = self.device_post(f"/host-bindings/{hb}/share/", {"display": DISPLAY, "local_confirm": True})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIsNone(self.heartbeat()["pending_host_binding"])

    def test_a_failed_or_closed_binding_is_not_offered(self):
        hb = self.create_binding()
        host_store.fail(hb, reason="test")
        self.assertIsNone(self.heartbeat()["pending_host_binding"])

    def test_a_lapsed_binding_is_not_offered(self):
        hb = self.create_binding()
        # Age it by rewriting its deadline: patching time.time would also break the
        # DPoP proof the heartbeat itself carries.
        key = host_store._key(hb)
        record = json.loads(cache.get(key))
        record["readiness_deadline"] = time.time() - 1
        cache.set(key, json.dumps(record), timeout=60)
        self.assertIsNone(self.heartbeat()["pending_host_binding"])

    def test_a_cache_outage_is_nothing_pending_not_a_failed_heartbeat(self):
        self.create_binding()
        with mock.patch.object(host_store, "_device_live_binding", side_effect=host_store.StoreUnavailable()):
            self.assertIsNone(self.heartbeat()["pending_host_binding"])

    def test_another_device_is_never_told(self):
        self.create_binding()
        other = PairedDevice.objects.create(
            owner=self.student, name="Second", platform="windows", arch="x64",
            public_jwk={"kty": "OKP"}, key_thumbprint="t-other",
            status=PairedDevice.STATUS_PAIRED,
        )
        self.assertIsNone(host_store.pending_for_device(other.id))
        self.assertIsNotNone(host_store.pending_for_device(self.device.id))

    def test_discovery_creates_and_grants_nothing(self):
        """Informing is not authorising: the binding is still awaiting the device's own
        local confirmation after any number of heartbeats."""
        hb = self.create_binding()
        for _ in range(3):
            self.heartbeat()
        self.assertEqual(host_store.get(hb)["state"], host_store.STATE_AWAITING)
        self.assertIsNone(host_store.get(hb)["capture"])


class RoomLabelTests(HostBindingRouteBase):

    def test_the_bound_device_reads_the_label(self):
        hb = self.create_binding()
        path = f"host-bindings/{hb}/"
        res = self.client.get(f"{BASE}/{path}", **self.device_headers(path, method="GET"))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["room_label"], (self.session.topic or "")[:120])

    def test_the_label_is_bounded(self):
        self.session.topic = "x" * 500
        self.session.save(update_fields=["topic"])
        hb = self.create_binding()
        self.assertEqual(len(host_store.get(hb)["room_label"]), 120)

    def test_room_wide_availability_never_carries_the_label(self):
        """Other participants see 'someone is available', not what the owner calls the room."""
        hb = self.create_binding()
        public = host_store.public_availability(host_store.get(hb))
        self.assertNotIn("room_label", public)
        self.assertNotIn("room_label", str(public))
