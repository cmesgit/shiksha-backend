"""Counsellor <-> learner messaging (decision D2): the rules, in one place.

  * OFF unless settings.COUNSELLING_MESSAGING_ENABLED (env, default False).
    An env flag rather than a GlobalSettings column on purpose: other
    branches already hold global_settings 0021/0022, and a third parallel
    number is the collision that nearly shipped once already.
  * A thread is the (counsellor, learner profile) pair, reached through any
    appointment between them that the caller may act on.
  * WRITABLE only while the pair has a pending/confirmed appointment, or a
    completed one within AFTERCARE days. Otherwise read-only: history stays
    visible, new posts are refused with a reason.
  * Plain text, 2000 chars, a per-sender rate limit. No attachments.
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

AFTERCARE = timedelta(days=14)
MAX_LEN = 2000
RATE_WINDOW = timedelta(minutes=1)
RATE_MAX = 10


def enabled():
    return bool(getattr(settings, "COUNSELLING_MESSAGING_ENABLED", False))


def closed_reason(counselor, learner_profile, now=None):
    """None if the pair may write; otherwise why not."""
    from .models import Appointment

    now = now or timezone.now()
    live = Appointment.objects.filter(
        counselor=counselor, learner_profile=learner_profile,
        status__in=(Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED),
    ).exists()
    if live:
        return None
    recent = Appointment.objects.filter(
        counselor=counselor, learner_profile=learner_profile,
        status=Appointment.STATUS_COMPLETED,
        scheduled_at__gte=now - AFTERCARE,
    ).exists()
    if recent:
        return None
    return ("Messages are open while you have a session booked, and for "
            "14 days after one. Book a session to write again.")


def thread(counselor, learner_profile):
    from .models import CaseMessage
    return CaseMessage.objects.filter(counselor=counselor,
                                      learner_profile=learner_profile)


def rate_limited(user, now=None):
    from .models import CaseMessage
    now = now or timezone.now()
    return CaseMessage.objects.filter(
        sender=user, created_at__gte=now - RATE_WINDOW).count() >= RATE_MAX
