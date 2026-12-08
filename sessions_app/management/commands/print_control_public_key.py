"""Print the control-token public key a companion pins.

    python manage.py print_control_public_key

The companion takes it as ``--trust-key <value>`` (repeat the flag to pin several during a
key rotation). Only the public key is needed: the companion derives the ``kid`` from it the
same way ``leases.key_id()`` does, so the two cannot be mismatched by hand.

Safe to run anywhere and to paste into a chat or a ticket: it prints no secret.
"""
import base64

from django.core.management.base import BaseCommand

from sessions_app.collaboration import leases


class Command(BaseCommand):
    help = "Print the control-token public key (and its kid) for a companion's --trust-key."

    def handle(self, *args, **options):
        raw = leases.public_key_raw()
        self.stdout.write(f"kid:        {leases.key_id()}")
        self.stdout.write(
            "trust-key:  " + base64.urlsafe_b64encode(raw).decode().rstrip("=")
        )
        self.stdout.write("")
        self.stdout.write("Run the companion with:  --trust-key <the trust-key value above>")
