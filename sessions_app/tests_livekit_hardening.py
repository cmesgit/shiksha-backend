"""Regression tests for the LiveKit-surface hardening pass.

Each test here pins a specific defect that shipped and was fixed; the
docstrings name the defect rather than the fix, so a future reader can tell
whether a failure means "the fix regressed" or "the rule changed".

Deliberately free of any real LiveKit call: this sandbox has no
LIVEKIT_API_KEY/SECRET (see shiksha-backend/CLAUDE.md), so every assertion
below targets a gate that runs BEFORE a token would be minted, or a pure
function. That is also why these are worth having — the gates are exactly the
part no integration test here can reach.
"""

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User

from .group_session_views import _chat_participant_check
from .models import GroupSession, GroupSessionJoinRequest
from .services import group_attendance, private_attendance


class ParseUserIdRejectsNonUserIdentityTests(TestCase):
    """A guest's LiveKit identity must not be read as a user id.

    Account-free visitors join the same room as members, with identity
    "guest_{guest.id}" (instant_guest_views). Splitting on the first "_"
    yielded the literal "guest", which the webhook handler then passed to
    User.objects.filter(id=...) against a UUIDField — raising ValidationError
    instead of returning empty, so every guest join and leave was recorded as
    a failed LiveKitWebhookEvent.
    """

    def test_guest_identity_is_not_a_user_id(self):
        for parse in (group_attendance.parse_user_id,
                      private_attendance.parse_user_id):
            with self.subTest(parser=parse.__module__):
                self.assertIsNone(parse("guest_0f6c6d1e9b1c4a7f8d2e3b4a5c6d7e8f"))

    def test_member_identity_still_parses(self):
        user_id = "8e0c1f2a-3b4c-4d5e-9f10-1112131415aa"
        session_id = "7d1b2c3d-4e5f-4a6b-8c9d-0e1f20212223"
        for parse in (group_attendance.parse_user_id,
                      private_attendance.parse_user_id):
            with self.subTest(parser=parse.__module__):
                self.assertEqual(parse(f"{user_id}_{session_id}"), user_id)

    def test_garbage_and_empty_are_none_not_exceptions(self):
        for parse in (group_attendance.parse_user_id,
                      private_attendance.parse_user_id):
            for raw in ("", None, "no-separator", "_", "not-a-uuid_abc"):
                with self.subTest(parser=parse.__module__, raw=raw):
                    self.assertIsNone(parse(raw))


class InstantRoomLobbyIsEnforcedOnChatTests(TestCase):
    """A denied visitor must not keep chat access to an instant room.

    Instant rooms are created with admit_mode="lobby", and the lobby was
    enforced only in join_group_session. _chat_participant_check short-
    circuited on session_type == "instant", so a user the host had explicitly
    DENIED could still read and post to the room's chat, and — via the same
    helper in consumers.py — hold a WebSocket that inflates active_connections.
    """

    def setUp(self):
        self.host = User.objects.create_user(
            username="lobby_host", email="lobby_host@test.com", password="pw",
        )
        self.visitor = User.objects.create_user(
            username="lobby_visitor", email="lobby_visitor@test.com", password="pw",
        )
        now = timezone.localtime(timezone.now())
        self.session = GroupSession.objects.create(
            host=self.host,
            topic="Instant lobby test",
            scheduled_date=now.date(),
            scheduled_time=now.time().replace(microsecond=0),
            duration_minutes=60,
            session_type="instant",
            status="live",
            admit_mode="lobby",
            room_name="group_session_lobby_test",
            short_code="lobby-test",
        )

    def _allowed(self, user):
        allowed, _ = _chat_participant_check(self.session, user)
        return allowed

    def test_host_always_allowed(self):
        self.assertTrue(self._allowed(self.host))

    def test_denied_visitor_is_refused(self):
        GroupSessionJoinRequest.objects.create(
            session=self.session, user=self.visitor, status="denied",
        )
        self.assertFalse(self._allowed(self.visitor))

    def test_pending_visitor_is_refused(self):
        GroupSessionJoinRequest.objects.create(
            session=self.session, user=self.visitor, status="pending",
        )
        self.assertFalse(self._allowed(self.visitor))

    def test_visitor_who_never_knocked_is_refused(self):
        self.assertFalse(self._allowed(self.visitor))

    def test_admitted_visitor_is_allowed(self):
        GroupSessionJoinRequest.objects.create(
            session=self.session, user=self.visitor, status="admitted",
        )
        self.assertTrue(self._allowed(self.visitor))

    def test_open_instant_room_is_still_link_access(self):
        """admit_mode="open" means the link IS the credential — unchanged."""
        self.session.admit_mode = "open"
        self.session.save(update_fields=["admit_mode"])
        self.assertTrue(self._allowed(self.visitor))


class PreflightRequiresViewAccessTests(TestCase):
    """preflight was the one GroupSession read endpoint with no access check.

    Its response embeds GroupSessionDetailSerializer, whose `invites` field
    carries every invitee's real name and student_id, plus the host's name and
    whether they are currently in the room. Any authenticated account that
    learned a scheduled session's UUID got the full roster and a presence
    oracle.
    """

    def setUp(self):
        self.host = User.objects.create_user(
            username="pf_host", email="pf_host@test.com", password="pw",
        )
        self.outsider = User.objects.create_user(
            username="pf_outsider", email="pf_outsider@test.com", password="pw",
        )
        now = timezone.localtime(timezone.now())
        self.scheduled = GroupSession.objects.create(
            host=self.host,
            topic="Scheduled preflight test",
            scheduled_date=now.date(),
            scheduled_time=now.time().replace(microsecond=0),
            duration_minutes=60,
            session_type="scheduled",
            status="scheduled",
            room_name="group_session_pf_scheduled",
            # short_code is unique with default="", so two rows in one test
            # both take "" and collide. Set it explicitly per fixture.
            short_code="pf-sched",
        )
        self.instant = GroupSession.objects.create(
            host=self.host,
            topic="Instant preflight test",
            scheduled_date=now.date(),
            scheduled_time=now.time().replace(microsecond=0),
            duration_minutes=60,
            session_type="instant",
            status="live",
            room_name="group_session_pf_instant",
            short_code="pf-instant",
        )
        self.client = APIClient()

    def _preflight(self, session, user):
        self.client.force_authenticate(user=user)
        return self.client.get(
            f"/api/sessions/group-sessions/{session.id}/preflight/"
        )

    def test_outsider_cannot_preflight_a_scheduled_session(self):
        self.assertEqual(self._preflight(self.scheduled, self.outsider).status_code, 404)

    def test_host_can_preflight_their_own_scheduled_session(self):
        self.assertEqual(self._preflight(self.scheduled, self.host).status_code, 200)

    def test_instant_rooms_stay_reachable_by_link(self):
        """InstantCollaborationPolicy.can_view returns True by design."""
        self.assertEqual(self._preflight(self.instant, self.outsider).status_code, 200)
