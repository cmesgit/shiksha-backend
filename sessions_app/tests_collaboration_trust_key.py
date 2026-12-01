"""The key a companion pins, and that the companion's derivation will agree with ours.

The Rust side derives the ``kid`` from the raw public key as
``base64url(sha256(raw)[:16])`` and has a test against a value computed here, so a drift
in either direction fails a test on one side or the other.
"""
import base64
import hashlib
from io import StringIO

from django.core.management import call_command
from django.test import SimpleTestCase

from .collaboration import leases


class TrustKeyTests(SimpleTestCase):

    def _run(self):
        out = StringIO()
        call_command("print_control_public_key", stdout=out)
        lines = dict(
            line.split(":", 1) for line in out.getvalue().splitlines() if ":" in line and "--" not in line
        )
        return {k.strip(): v.strip() for k, v in lines.items()}

    def test_the_command_prints_the_raw_key_and_the_kid(self):
        got = self._run()
        raw = base64.urlsafe_b64decode(got["trust-key"] + "=" * (-len(got["trust-key"]) % 4))
        self.assertEqual(len(raw), 32, "a raw Ed25519 public key")
        self.assertEqual(got["kid"], leases.key_id())

    def test_the_kid_is_exactly_what_a_companion_will_derive_from_the_printed_key(self):
        """The companion computes base64url(sha256(raw)[:16]); this is that computation."""
        got = self._run()
        raw = base64.urlsafe_b64decode(got["trust-key"] + "=" * (-len(got["trust-key"]) % 4))
        derived = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()[:16]).decode().rstrip("=")
        self.assertEqual(derived, got["kid"])

    def test_nothing_secret_is_printed(self):
        out = StringIO()
        call_command("print_control_public_key", stdout=out)
        self.assertNotIn("PRIVATE", out.getvalue())
        private_raw = leases._signing_key().private_bytes_raw()
        self.assertNotIn(
            base64.urlsafe_b64encode(private_raw).decode().rstrip("="), out.getvalue()
        )
