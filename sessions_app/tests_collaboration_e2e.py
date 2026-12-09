"""RC-016 — group assistance, the seams the end-to-end run exercised.

The full flow is proven against a real server by
`shiksha-remote-companion/e2e/run_linux.py` (see
`docs/architecture/shiksha-remote/evidence/group-e2e.md`). These tests pin the
one server defect that run found, so it cannot come back without a red test:

    a controller whose tab reconnected to LiveKit heartbeats its OLD binding with
    its NEW SID and is told 409 `participant_sid_changed`, "register a new
    binding" — but the old binding stayed usable until its TTL. It could still
    open a control request, and that ghost then blocked the reconnected tab's
    real request as `request_pending`.

`remote-control-protocol.md` §states says a SID change takes approved, active
and paused grants to `failed` (`disconnected`). The browser heartbeat refused
but closed nothing; it now closes the binding and runs the same cascade
page-leave does.

Every test here goes through the HTTP routes a browser uses and asserts what a
user would see, not a helper's return value.
"""

from __future__ import annotations

import uuid

from sessions_app.collaboration import bindings as binding_store
from sessions_app.collaboration import grants as grant_svc
from sessions_app.collaboration.policy import Principal
from sessions_app.models import RemoteControlGrant

from .tests_collaboration_grant_routes import GrantRouteBase
from .tests_collaboration_policy import BASE, ORIGIN


class ReconnectNeedsAFreshRequestTests(GrantRouteBase):

    def _owner(self):
        return Principal(user=self.student2, auth_sid="sess-2",
                         context="learner", profile_id="p1")

    def _enable_assistance(self):
        from sessions_app.collaboration import host_bindings
        host_bindings.set_allow_requests(self.host_binding, allow=True,
                                         principal=self._owner())

    def _reconnect(self):
        """The controller's tab reconnects: same binding id, a NEW LiveKit SID."""
        return self.post(self.as_controller(),
                         f"/bindings/{self.controller_binding}/heartbeat/",
                         {"participant_sid": "PA_reconnected"}, idem=None)

    def _request(self, binding_id):
        return self.post(self.as_controller(), "/grants/", {
            "controller_binding_id": binding_id,
            "host_binding_id": self.host_binding,
            "capabilities": ["pointer.move"]})

    # -- the refusal is unchanged ------------------------------------------

    def test_a_changed_sid_is_still_a_409_telling_the_tab_to_rebind(self):
        res = self._reconnect()
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(res.json()["code"], "participant_sid_changed")

    # -- what it now also does ---------------------------------------------

    def test_a_changed_sid_closes_the_old_binding(self):
        self.assertIsNotNone(binding_store.get(self.controller_binding))
        self._reconnect()
        self.assertIsNone(binding_store.get(self.controller_binding))

    def test_a_changed_sid_ends_a_pending_request_on_that_binding(self):
        """A request that never reached approval ends `revoked`, not `failed` —
        the transition table's choice, not this fix's — with the reason kept."""
        self.assertEqual(self.grant.status, grant_svc.REQUESTED)
        self._reconnect()
        self.grant.refresh_from_db()
        self.assertIn(self.grant.status, grant_svc.TERMINAL)
        self.assertEqual(self.grant.reason, "disconnected")

    def test_a_changed_sid_fails_an_approved_grant_on_that_binding(self):
        """Approved is not yet active, but the companion would act on it next."""
        grant_svc.decide(self.grant.public_id, principal=self._owner(),
                         allow=True, capabilities=["pointer.move"],
                         expected_version=self.grant.version)
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, grant_svc.APPROVED)

        self._reconnect()
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, grant_svc.FAILED)
        self.assertEqual(self.grant.reason, "disconnected")

    def test_the_owner_no_longer_sees_a_request_from_a_vanished_tab(self):
        """What the owner's page renders comes from the snapshot."""
        self._reconnect()
        res = self.client_for(self.student2, sid="sess-2").get(
            f"{BASE}/grants/{self.grant.public_id}/", HTTP_ORIGIN=ORIGIN)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertNotIn(res.json()["state"], ("requested", "approved", "active", "paused"))

    def test_the_old_binding_cannot_open_a_new_request(self):
        self._enable_assistance()
        # Clear setUp's pending request first: one-pending-per-(controller, device)
        # would otherwise refuse this as `request_pending` and the test would pass
        # without the fix (it did, until this line).
        grant_svc.terminate(self.grant.public_id, reason="user_stop",
                            actor_user=self.student)
        self._reconnect()
        before = RemoteControlGrant.objects.count()
        res = self._request(self.controller_binding)
        self.assertGreaterEqual(res.status_code, 400, res.content)
        self.assertEqual(RemoteControlGrant.objects.count(), before)

    def test_a_reconnected_tab_can_ask_again_and_it_is_only_a_request(self):
        """🔴 The user-visible half of the bug: with the ghost gone, the
        reconnected tab's own request is accepted — as a REQUEST, needing the
        owner again. Nothing about the earlier approval carries over."""
        self._enable_assistance()
        self._reconnect()

        fresh = str(uuid.uuid4())
        self._store_binding(fresh, self.student)
        res = self._request(fresh)
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["state"], "requested")
        self.assertNotEqual(res.json()["id"], str(self.grant.public_id))

    def test_a_heartbeat_with_the_right_sid_still_renews(self):
        """The fix must not close a binding that is fine."""
        res = self.post(self.as_controller(),
                        f"/bindings/{self.controller_binding}/heartbeat/",
                        {"participant_sid": f"PA_{self.student.username}"}, idem=None)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIsNotNone(binding_store.get(self.controller_binding))
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, grant_svc.REQUESTED)

    def test_someone_else_cannot_close_my_binding_by_claiming_a_new_sid(self):
        """Closing is a side effect of a refusal, so who may trigger it matters:
        only the binding's own principal reaches the SID comparison."""
        res = self.post(self.client_for(self.student2, sid="sess-2"),
                        f"/bindings/{self.controller_binding}/heartbeat/",
                        {"participant_sid": "PA_reconnected"}, idem=None)
        self.assertNotEqual(res.status_code, 200)
        self.assertIsNotNone(binding_store.get(self.controller_binding))
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, grant_svc.REQUESTED)


class CompanionCrashEndsItsGrantsTests(GrantRouteBase):
    """RC-016's `crash` round: a companion SIGKILLed mid-grant left the grant
    `active` on the server until its 10-minute hard expiry — the owner's page
    still said "being controlled" and the device's live-grant slot stayed
    taken. LiveKit's signed `participant_left` for the companion now ends it,
    as `remote-control-protocol.md` §states requires (crash -> `failed`).

    🔴 `captureOnCommitCallbacks(execute=True)`: the cascade runs on commit, and
    without it the callback never runs and these would pass having exercised
    nothing (CLAUDE.md, session recording rule 7).
    """

    def _approve(self):
        grant_svc.decide(self.grant.public_id,
                         principal=Principal(user=self.student2, auth_sid="sess-2",
                                             context="learner", profile_id="p1"),
                         allow=True, capabilities=["pointer.move"],
                         expected_version=self.grant.version)
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, grant_svc.APPROVED)

    def _companion_left(self, identity):
        from types import SimpleNamespace
        from livestream import views as lv
        event = SimpleNamespace(
            event="participant_left",
            room=SimpleNamespace(name=self.session.room_name),
            participant=SimpleNamespace(identity=identity))
        with self.captureOnCommitCallbacks(execute=True):
            lv._handle_participant_left(event)
        self.grant.refresh_from_db()

    def test_the_companion_leaving_fails_its_live_grant(self):
        self._approve()
        self._companion_left(f"rcdev_{self.host_binding}")
        self.assertEqual(self.grant.status, grant_svc.FAILED)
        self.assertEqual(self.grant.reason, "disconnected")

    def test_another_companion_leaving_touches_nothing(self):
        """The identity names one share; a different one is not this grant's."""
        self._approve()
        self._companion_left(f"rcdev_{uuid.uuid4()}")
        self.assertEqual(self.grant.status, grant_svc.APPROVED)

    def test_a_malformed_companion_identity_touches_nothing(self):
        self._approve()
        self._companion_left(f"rcdev_{self.host_binding}x")
        self.assertEqual(self.grant.status, grant_svc.APPROVED)

    def test_a_grant_its_own_revoke_already_ended_is_left_as_it_was(self):
        """The usual order: the companion revokes, then leaves. The leave must
        not rewrite the recorded reason."""
        self._approve()
        grant_svc.terminate(self.grant.public_id, reason="user_stop",
                            actor_user=self.student2)
        self.grant.refresh_from_db()
        before = (self.grant.status, self.grant.reason, self.grant.version)
        self._companion_left(f"rcdev_{self.host_binding}")
        self.assertEqual((self.grant.status, self.grant.reason, self.grant.version), before)

    def test_the_companion_is_still_not_an_attendee(self):
        """The existing exclusion is unchanged: no attendance row appears."""
        from sessions_app.models import GroupSessionAttendanceInterval
        self._companion_left(f"rcdev_{self.host_binding}")
        self.assertFalse(GroupSessionAttendanceInterval.objects.filter(
            session=self.session).exists())
