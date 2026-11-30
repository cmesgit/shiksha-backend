"""Regression tests for the LiveKit-surface hardening pass (livestream).

As with sessions_app/tests_livekit_hardening.py, nothing here touches a real
LiveKit call — this sandbox has no credentials. Every assertion targets a gate
that runs before any token is minted, or a pure helper.
"""

from django.test import TestCase

from accounts.models import User

from .views import _clean_target_id


class CleanTargetIdTests(TestCase):
    """Moderation endpoints 500'd on a malformed or unknown `user_id`.

    `User.id` is a UUIDField, so an arbitrary string reaching
    LiveSessionRemoval.objects.filter(user_id=...) /
    .update_or_create(user_id=...) raised Django's ValidationError, which DRF
    does not translate into a 400. A syntactically valid UUID for a user who
    does not exist was worse on the remove path: the FK made it an
    IntegrityError. Both surfaced as 500s to the teacher.

    Existence is also checked so a teacher cannot pre-create a removal row
    barring an arbitrary account that was never in their class.
    """

    @classmethod
    def setUpTestData(cls):
        cls.real = User.objects.create_user(
            username="mod_target", email="mod_target@test.com", password="pw",
        )

    def test_missing_id_is_400(self):
        target, err = _clean_target_id(None)
        self.assertIsNone(target)
        self.assertEqual(err.status_code, 400)

    def test_non_uuid_is_400_not_an_exception(self):
        target, err = _clean_target_id("'; DROP TABLE --")
        self.assertIsNone(target)
        self.assertEqual(err.status_code, 400)

    def test_wellformed_uuid_for_unknown_user_is_404(self):
        target, err = _clean_target_id("8e0c1f2a-3b4c-4d5e-9f10-1112131415aa")
        self.assertIsNone(target)
        self.assertEqual(err.status_code, 404)

    def test_real_user_passes_and_normalises(self):
        target, err = _clean_target_id(str(self.real.id))
        self.assertIsNone(err)
        self.assertEqual(target, str(self.real.id))
