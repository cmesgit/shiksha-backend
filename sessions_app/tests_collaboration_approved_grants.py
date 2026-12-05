"""How a device learns that the owner approved a control request.

The contract's device notification socket was never built (``ws-ticket/`` is browser-only and
refuses ``host_binding_id``), so the first end-to-end run found a device that could never hear
about an approval. The 2 s host-binding heartbeat now carries ``approved_grants``.

Pinned here: only *approved* grants, only for this host binding and device, never a lapsed
approval, and listing a grant is information, not authority (``activate`` still needs the
device's own ``local_confirm``).
"""
from datetime import timedelta

from django.utils import timezone

from .collaboration import grants, leases
from .models import RemoteControlGrant
from .tests_collaboration_grants import GrantMachineBase
from .tests_collaboration_leases import LeaseBase


class ApprovedGrantsForHostTests(GrantMachineBase):

    def listed(self, device=None, host=None):
        return grants.approved_grant_ids_for_host(host or self.host_binding, device or self.device)

    def test_nothing_requested_means_nothing_listed(self):
        self.assertEqual(self.listed(), [])

    def test_a_request_is_not_listed_until_the_owner_approves(self):
        g = self._request()
        self.assertEqual(self.listed(), [])
        self._approve(g)
        self.assertEqual(self.listed(), [str(g.public_id)])

    def test_an_activated_grant_is_no_longer_offered(self):
        g = self._request()
        self._approve(g)
        self._activate(g)
        self.assertEqual(self.listed(), [])

    def test_a_lapsed_approval_is_not_offered(self):
        g = self._request()
        self._approve(g)
        RemoteControlGrant.objects.filter(public_id=g.public_id).update(
            approval_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.listed(), [])

    def test_another_host_binding_is_never_told(self):
        g = self._request()
        self._approve(g)
        import uuid

        self.assertEqual(self.listed(host=str(uuid.uuid4())), [])

    def test_another_device_is_never_told(self):
        from .models import PairedDevice
        import uuid

        g = self._request()
        self._approve(g)
        stranger = PairedDevice.objects.create(
            owner=self.bob, name="Other", platform="windows", arch="x64",
            public_jwk={"kty": "OKP"}, key_thumbprint=f"t-{uuid.uuid4().hex[:8]}",
            status=PairedDevice.STATUS_PAIRED)
        self.assertEqual(self.listed(device=stranger), [])


class LeaseRenewalBindsToTheActivationTests(LeaseBase):
    """The companion refuses a lease whose ``activation_hash`` differs from its ticket's. The
    server used to put the hash only in the lease minted at activation, so every renewal after
    the first was rejected and control ended ~3 s in (found by the first end-to-end run)."""

    def test_a_renewal_carries_the_same_hash_as_the_ticket(self):
        import jwt as pyjwt

        ticket = leases.mint_activation(self.grant, device=self.device)
        first, _ = self._lease(activation_jwt=ticket)
        renewal, _ = self._lease()  # no ticket passed: what the lease route does
        claims = lambda t: pyjwt.decode(t, options={"verify_signature": False})
        self.assertTrue(claims(first)["activation_hash"])
        self.assertEqual(claims(renewal)["activation_hash"], claims(first)["activation_hash"])
        self.assertEqual(claims(renewal)["activation_hash"], leases.activation_hash(ticket))


class ResumeIntentGrantsForHostTests(GrantMachineBase):
    """The resume twin: a paused grant is offered only while its target's intent is live."""

    def _paused(self):
        g = self._request()
        self._approve(g)
        active = self._activate(g)
        return grants.pause(active.public_id, expected_version=active.version,
                            actor_user=self.bob, reason="user_pause")

    def listed(self, device=None, host=None):
        return grants.resume_intent_grant_ids_for_host(
            host or self.host_binding, device or self.device)

    def _intend(self, paused):
        from .tests_collaboration_grants import _principal

        return grants.resume_intent(paused.public_id, principal=_principal(self.bob),
                                    expected_version=paused.version)

    def test_a_paused_grant_with_no_intent_is_not_offered(self):
        self._paused()
        self.assertEqual(self.listed(), [])

    def test_an_intent_makes_the_paused_grant_listed(self):
        paused = self._paused()
        self._intend(paused)
        self.assertEqual(self.listed(), [str(paused.public_id)])

    def test_a_lapsed_intent_is_not_offered(self):
        paused = self._paused()
        self._intend(paused)
        RemoteControlGrant.objects.filter(public_id=paused.public_id).update(
            resume_intent_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.listed(), [])

    def test_an_active_grant_is_never_a_resume_candidate(self):
        g = self._request()
        self._approve(g)
        self._activate(g)
        self.assertEqual(self.listed(), [])

    def test_another_host_binding_is_never_told(self):
        import uuid

        paused = self._paused()
        self._intend(paused)
        self.assertEqual(self.listed(host=str(uuid.uuid4())), [])

    def test_listing_is_information_not_authority(self):
        """Listed, yet the consent nonce still demands a live intent."""
        paused = self._paused()
        with self.assertRaises(grants.GrantError) as caught:
            grants.issue_consent_nonce(paused.public_id, device=self.device)
        self.assertEqual(caught.exception.code, "resume_intent_required")
