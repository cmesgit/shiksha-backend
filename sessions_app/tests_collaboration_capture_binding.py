"""The activation ticket binds to the *live* capture.

The companion compares a ticket's ``track_sid``, ``display_id`` and companion identity with
what it actually published, and refuses on any difference. Before this, nothing wrote those
onto the grant, so every real ticket carried ``null``/empty values and every real activation
was refused. Found by testing the companion against real server output.

Pinned here: the values are copied from the host binding at **activation** (not request), a
dead or different capture refuses activation, and the signed claims carry them.
"""
from unittest import mock

from django.core.cache import cache

from .collaboration import grants, host_bindings as host_store, leases
from .tests_collaboration_grants import GrantMachineBase


class CaptureBindingTests(GrantMachineBase):

    def _approved(self):
        grant = self._request()
        self._approve(grant)
        return grant

    def test_activation_copies_the_live_capture_onto_the_grant(self):
        grant = self._activate(self._approved())
        grant.refresh_from_db()
        self.assertEqual(grant.track_sid, "TR_screen")
        self.assertEqual(grant.companion_sid, "PA_companion")
        self.assertEqual(grant.companion_identity, f"rcdev_{self.host_binding}")
        self.assertEqual(grant.display_descriptor["display_id"], "DISPLAY1")

    def test_the_signed_ticket_carries_the_capture_the_companion_will_compare(self):
        grant = self._activate(self._approved())
        grant.refresh_from_db()
        claims = leases.verify_activation(leases.mint_activation(grant, device=self.device))
        self.assertEqual(claims["track_sid"], "TR_screen")
        self.assertEqual(claims["display_id"], "DISPLAY1")
        self.assertEqual(claims["companion_sid"], "PA_companion")
        self.assertEqual(claims["companion_identity"], f"rcdev_{self.host_binding}")
        self.assertEqual(claims["capture_generation"], 3)

    def test_a_capture_that_restarted_since_the_request_is_the_one_in_the_ticket(self):
        """Read at activation, not request: the ticket must match what is live now."""
        grant = self._approved()
        host_store.mark_ready(self.host_binding, device=self.device,
                              participant_sid="PA_companion", track_sid="TR_new",
                              capture_generation=3, verify_sid=lambda *a: True)
        grant = self._activate(grant)
        grant.refresh_from_db()
        self.assertEqual(grant.track_sid, "TR_new")

    def test_a_failed_share_has_already_ended_its_grants_so_activation_is_an_invalid_state(self):
        grant = self._approved()
        nonce = grants.issue_consent_nonce(grant.public_id, device=self.device)
        grant.refresh_from_db()
        host_store.fail(self.host_binding, reason="test")
        with self.assertRaises(grants.GrantError) as caught:
            grants.activate(grant.public_id, device=self.device, consent_nonce=nonce,
                            expected_version=grant.version, capture_generation=3,
                            local_confirm=True)
        self.assertEqual(caught.exception.status, 409)
        grant.refresh_from_db()
        self.assertNotEqual(grant.status, grants.ACTIVE)

    def test_activation_is_refused_when_the_share_has_lapsed(self):
        """The binding expires on its own (6 s TTL) without anything writing a failure; the
        grant is still approved, and there is no live capture to bind a ticket to."""
        grant = self._approved()
        nonce = grants.issue_consent_nonce(grant.public_id, device=self.device)
        grant.refresh_from_db()
        cache.delete(host_store._key(self.host_binding))
        with self.assertRaises(grants.GrantError) as caught:
            grants.activate(grant.public_id, device=self.device, consent_nonce=nonce,
                            expected_version=grant.version, capture_generation=3,
                            local_confirm=True)
        self.assertEqual((caught.exception.code, caught.exception.status), ("capture_lost", 409))
        grant.refresh_from_db()
        self.assertEqual(grant.status, grants.APPROVED, "a refused activation changes nothing")

    def test_activation_is_refused_when_the_generation_is_not_the_shares(self):
        grant = self._approved()
        nonce = grants.issue_consent_nonce(grant.public_id, device=self.device)
        grant.refresh_from_db()
        with self.assertRaises(grants.GrantError) as caught:
            grants.activate(grant.public_id, device=self.device, consent_nonce=nonce,
                            expected_version=grant.version, capture_generation=9,
                            local_confirm=True)
        self.assertEqual((caught.exception.code, caught.exception.status), ("capture_mismatch", 409))
        grant.refresh_from_db()
        self.assertEqual(grant.status, grants.APPROVED)

    def test_a_store_outage_is_a_503_not_an_activation(self):
        """Failing open during the outage that hides a vanished capture is the wrong way."""
        grant = self._approved()
        nonce = grants.issue_consent_nonce(grant.public_id, device=self.device)
        grant.refresh_from_db()
        with mock.patch.object(host_store, "get", side_effect=host_store.StoreUnavailable()):
            with self.assertRaises(grants.GrantError) as caught:
                grants.activate(grant.public_id, device=self.device, consent_nonce=nonce,
                                expected_version=grant.version, capture_generation=3,
                                local_confirm=True)
        self.assertEqual((caught.exception.code, caught.exception.status), ("dependency_unavailable", 503))


class CaptureMovedUnderALiveGrantTests(GrantMachineBase):
    """Note: The capture must not be swapped under a grant that is already live.

    `heartbeat` always refused a changed descriptor; `ready/` absorbed it
    silently, and nothing re-checked at lease time — so the same change was
    fatal on one route and invisible on the other, and leases kept minting
    against a generation the owner never consented to. Only the paired device
    can reach `ready/`, so this was an invariant failure rather than a
    controller bypass, but the server should not be the component that forgets
    what was consented to.
    """

    def _activated(self):
        grant = self._request()
        self._approve(grant)
        grant.refresh_from_db()
        nonce = grants.issue_consent_nonce(grant.public_id, device=self.device)
        grant.refresh_from_db()
        return grants.activate(grant.public_id, device=self.device,
                               consent_nonce=nonce,
                               expected_version=grant.version,
                               capture_generation=3, local_confirm=True)

    def _redeclare(self, *, track_sid="TR_other", generation=4):
        return host_store.mark_ready(
            self.host_binding, device=self.device,
            participant_sid="PA_companion", track_sid=track_sid,
            capture_generation=generation, verify_sid=lambda *a: True)

    def test_moving_the_capture_under_an_active_grant_is_refused(self):
        self._activated()
        with self.assertRaises(host_store.HostBindingError) as caught:
            self._redeclare()
        self.assertEqual((caught.exception.code, caught.exception.status),
                         ("capture_changed", 409))

    def test_and_it_ends_the_grant_rather_than_leaving_it_live(self):
        """Refusing the call is not enough on its own: the grant that was
        authorised against the old capture must stop, the way it does when the
        same change arrives on the heartbeat."""
        from sessions_app.models import RemoteControlGrant

        grant = self._activated()
        with self.assertRaises(host_store.HostBindingError):
            self._redeclare()
        after = RemoteControlGrant.objects.get(pk=grant.pk)
        self.assertNotEqual(after.status, grants.ACTIVE)

    def test_re_declaring_the_SAME_capture_is_still_fine(self):
        """The negative control. A companion that re-sends what it already
        published has not moved anything, and must not be punished for it."""
        self._activated()
        rec = self._redeclare(track_sid="TR_screen", generation=3)
        self.assertEqual(rec["state"], host_store.STATE_READY)

    def test_re_declaring_before_activation_is_still_fine(self):
        """Note: The case that makes this scoped rather than blanket. Re-entering
        `ready/` after a capture restart is how the flow is meant to work while
        a grant is only REQUESTED or APPROVED — the ticket is not minted yet,
        and the server learns the generation at activation. Breaking this would
        break the restart path the existing tests already pin."""
        grant = self._request()
        self._approve(grant)
        rec = self._redeclare()
        self.assertEqual(rec["state"], host_store.STATE_READY)
        self.assertEqual(rec["capture_generation"], 4)
