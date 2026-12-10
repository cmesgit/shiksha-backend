"""OD-03: remote assistance is off when a room is broadcast or recording is not
known to be off (``docs/architecture/shiksha-remote/grant-session-policy-proposal.md``).

Three layers are tested, because the decision is only real if all three hold:

* the derivation (``policy.session_policy``): what the server *says*;
* the enforcement (``grants``/``leases``): that it actually *refuses*;
* the record (``Grant.policy`` and the activation audit row): that the companion can
  read it and there is a trace of what the owner was told.

Note: The fail-closed rows matter most: every way of not knowing must come out as a value
that blocks, never as "off".
"""
import uuid
from datetime import datetime
from unittest import mock

from django.test import TestCase

from global_settings.models import GlobalSettings

from .collaboration import grant_views, grants, leases, policy
from .models import CollaborationAuditEvent
from .tests_collaboration_grants import CAPS, GrantMachineBase
from .tests_collaboration_leases import LeaseBase


def _recording_switch(on):
    conf = GlobalSettings.load()
    conf.live_recording_enabled = on
    conf.save(update_fields=["live_recording_enabled"])


class DerivationTests(TestCase):

    def test_a_participant_only_context_with_the_switch_off_is_recording_off_no_broadcast(self):
        _recording_switch(False)
        for kind in ("group", "private"):
            p = policy.session_policy({"kind": kind, "id": str(uuid.uuid4())})
            self.assertEqual((p["recording"], p["broadcast"]), ("off", False), kind)

    def test_with_the_switch_on_the_answer_is_unknown_never_off(self):
        """The switch being on says recording is allowed on the platform. It cannot say
        whether *this* room is being recorded, so it must not read as "off"."""
        _recording_switch(True)
        p = policy.session_policy({"kind": "group", "id": "x"})
        self.assertEqual(p["recording"], "unknown")

    def test_a_live_class_is_a_broadcast_and_never_recording_off(self):
        _recording_switch(False)
        p = policy.session_policy({"kind": "live", "id": "x"})
        self.assertTrue(p["broadcast"])
        self.assertEqual(p["recording"], "unknown")

    def test_an_unknown_or_missing_context_is_broadcast_and_unknown(self):
        _recording_switch(False)
        for ref in ({"kind": "skill", "id": "x"}, {"kind": "banana"}, {}, None):
            p = policy.session_policy(ref)
            self.assertEqual((p["recording"], p["broadcast"]), ("unknown", True), ref)

    def test_a_settings_failure_fails_closed(self):
        with mock.patch.object(GlobalSettings, "load", side_effect=RuntimeError("db down")):
            p = policy.session_policy({"kind": "group", "id": "x"})
        self.assertEqual(p["recording"], "unknown")

    def test_as_of_is_a_parseable_timestamp(self):
        p = policy.session_policy({"kind": "group", "id": "x"})
        self.assertIsInstance(datetime.fromisoformat(p["as_of"]), datetime)

    def test_only_off_and_no_broadcast_allows_assistance(self):
        ok = {"recording": "off", "broadcast": False}
        self.assertIsNone(policy.assistance_block(ok))
        self.assertEqual(policy.assistance_block({**ok, "broadcast": True}), "broadcast")
        for value in ("on", "unknown", "", None, "OFF", "false"):
            self.assertEqual(policy.assistance_block({**ok, "recording": value}), "recording", value)
        self.assertEqual(policy.assistance_block({}), "recording", "an empty policy blocks")


class EnforcementTests(GrantMachineBase):

    def test_the_ref_is_derived_from_the_session_not_asserted_by_the_caller(self):
        """Note: `request_control` used to pass a hardcoded {"kind": "group"}.

        It is the one OD-03 call site with no grant to ask, so it named the
        kind itself — and a gate told its own answer is not a gate. Every
        other call site passes `grant.session_ref()`. A session this adapter
        does not recognise must come out as something `session_policy`
        blocks, never as a quiet "group".
        """
        self.assertEqual(policy.session_ref_for(self.session),
                         {"kind": "group", "id": str(self.session.pk)})

        class NotASession:
            pk = uuid.uuid4()

        ref = policy.session_ref_for(NotASession())
        self.assertIsNone(ref["kind"])
        blocked = policy.session_policy(ref)
        self.assertEqual((blocked["recording"], blocked["broadcast"]),
                         ("unknown", True))
        self.assertEqual(policy.assistance_block(blocked), "broadcast")

    def test_by_default_nothing_changes(self):
        """The switch is off by default, so existing behaviour is untouched."""
        _recording_switch(False)
        grant = self._request()
        self._approve(grant)
        self.assertEqual(self._activate(grant).status, grants.ACTIVE)

    def test_a_request_is_refused_when_recording_cannot_be_ruled_out(self):
        _recording_switch(True)
        with self.assertRaises(grants.GrantError) as caught:
            self._request()
        self.assertEqual((caught.exception.code, caught.exception.status), ("assistance_unavailable", 409))

    def test_an_allow_is_refused_if_the_policy_changed_after_the_request(self):
        grant = self._request()
        _recording_switch(True)
        with self.assertRaises(grants.GrantError) as caught:
            self._approve(grant)
        self.assertEqual(caught.exception.code, "assistance_unavailable")

    def test_a_decline_still_works_under_a_blocking_policy(self):
        """Saying no must never be blocked: it is the safe direction."""
        grant = self._request()
        _recording_switch(True)
        declined = grants.decide(
            grant.public_id, principal=self._bob_principal(), allow=False,
            capabilities=[], expected_version=grant.version,
        )
        self.assertEqual(declined.status, grants.DECLINED)

    def test_a_consent_nonce_is_not_issued_under_a_blocking_policy(self):
        grant = self._request()
        self._approve(grant)
        _recording_switch(True)
        with self.assertRaises(grants.GrantError) as caught:
            grants.issue_consent_nonce(grant.public_id, device=self.device)
        self.assertEqual(caught.exception.code, "assistance_unavailable")

    def test_activation_is_refused_if_the_policy_changed_after_the_nonce(self):
        grant = self._request()
        self._approve(grant)
        nonce = grants.issue_consent_nonce(grant.public_id, device=self.device)
        grant.refresh_from_db()
        _recording_switch(True)
        with self.assertRaises(grants.GrantError) as caught:
            grants.activate(
                grant.public_id, device=self.device, consent_nonce=nonce,
                expected_version=grant.version, capture_generation=1, local_confirm=True,
            )
        self.assertEqual(caught.exception.code, "assistance_unavailable")

    def test_stopping_still_works_when_the_policy_turns_blocking(self):
        grant = self._request()
        self._approve(grant)
        active = self._activate(grant)
        _recording_switch(True)
        stopped = grants.terminate(active.public_id, reason="session_ended", actor_user=self.bob)
        self.assertEqual(stopped.status, grants.REVOKED)

    def _bob_principal(self):
        from .tests_collaboration_grants import _principal
        return _principal(self.bob)


class RecordKeepingTests(GrantMachineBase):

    def test_the_serialised_grant_carries_the_policy(self):
        _recording_switch(False)
        grant = self._request()
        body = grant_views.serialize_grant(grant)
        self.assertEqual(
            (body["policy"]["recording"], body["policy"]["broadcast"]), ("off", False)
        )
        self.assertIn("as_of", body["policy"])

    def test_the_policy_in_a_read_follows_the_switch_not_a_stored_copy(self):
        grant = self._request()
        self.assertEqual(grant_views.serialize_grant(grant)["policy"]["recording"], "off")
        _recording_switch(True)
        self.assertEqual(grant_views.serialize_grant(grant)["policy"]["recording"], "unknown")

    def test_activation_records_what_the_owner_was_told(self):
        grant = self._request()
        self._approve(grant)
        self._activate(grant)
        row = CollaborationAuditEvent.objects.filter(
            event_type="grant.activated", resource_id=str(grant.public_id)
        ).get()
        self.assertEqual(row.metadata["policy"]["recording"], "off")
        self.assertFalse(row.metadata["policy"]["broadcast"])


class LeaseTests(LeaseBase):

    def test_a_lease_is_refused_once_recording_can_no_longer_be_ruled_out(self):
        """D4: authority must not outlive the policy it was granted under. A lease is
        re-read every second, so this ends a live grant within its 3 s bound."""
        self.assertTrue(self._lease())  # fine while the policy holds
        _recording_switch(True)
        with self.assertRaises(grants.GrantError) as caught:
            self._lease()
        self.assertEqual(caught.exception.code, "assistance_unavailable")
