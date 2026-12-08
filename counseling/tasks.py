"""Celery tasks for counselling.

expire_stale_requests — when GlobalSettings.counselling_booking_requires_approval
is on, a booking waits as PENDING for the counsellor. Nothing used to end
that wait: an unanswered request held its slot (it does now, see
services.HOLDING_STATUSES), stayed "Awaiting counsellor approval" on the
student's card, and then silently fell out of every list once its time
passed. This sweep closes a request the counsellor has not answered by
REQUEST_EXPIRY_LEAD before the start, frees the slot, and tells both sides.
"""
from celery import shared_task
from django.db import transaction
from django.utils import timezone


@shared_task(name="counseling.expire_stale_requests")
def expire_stale_requests():
    from notifications.services import notify

    from . import services
    from .models import Appointment

    cutoff = timezone.now() + services.REQUEST_EXPIRY_LEAD
    expired = []
    with transaction.atomic():
        stale = list(
            Appointment.objects.select_for_update()
            .select_related("counselor__user", "learner_profile", "booked_by")
            .filter(status=Appointment.STATUS_PENDING, scheduled_at__lte=cutoff)
        )
        for appt in stale:
            appt.status = Appointment.STATUS_CANCELLED
            appt.cancel_reason = "Your counsellor didn't respond in time."
            appt.cancelled_by = None
            appt.save(update_fields=["status", "cancel_reason",
                                     "cancelled_by", "updated_at"])
            expired.append(appt)

    for appt in expired:
        label = timezone.localtime(appt.scheduled_at).strftime("%a %d %b, %I:%M %p")
        notify(
            recipient=appt.booked_by,
            verb="counseling.expired",
            title=f"Request to {appt.counselor.display_name} expired",
            body=(f"{appt.counselor.display_name} didn't reply in time for {label}. "
                  "Please pick another time or another counsellor."),
            link_url="/counseling/history",
            payload={"appointment_id": appt.id},
            audience_role="STUDENT",
            learner_profile=appt.learner_profile,
        )
        notify(
            recipient=appt.counselor.user,
            verb="counseling.expired",
            title=f"Request expired: {appt.learner_profile.display_name}",
            body=f"The request for {label} expired before you answered it.",
            link_url="/counselor/history",
            payload={"appointment_id": appt.id},
            audience_role="COUNSELOR",
        )
    return len(expired)
