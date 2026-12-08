"""In-app counselling room (COUNSELLING_FLOW_PLAN.md decision D1).

A counselling session used to happen wherever the counsellor's pasted
`meeting_link` pointed — no join window, no record of who came, nothing the
platform could stand behind for a conversation that is often with a minor.
This module puts it in a LiveKit room like every other live session on the
platform; `meeting_link` stays as an optional fallback.

Rules, in one place so the student and counsellor endpoints cannot drift:

  * only a CONFIRMED appointment is joinable (a request is not a session);
  * the room opens JOIN_LEAD before the start and closes JOIN_GRACE after
    the scheduled end — enforced at join time, not by a sweep;
  * each side's first entry is stamped (counselor_joined_at /
    student_joined_at), so "no-show" can be told apart from "nobody came";
  * no recording, ever. The livestream webhook routes events by
    LiveSession.room_name, which a `counseling-…` room never matches, so
    no egress can start for it (livestream/views.py livekit_webhook).
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

JOIN_LEAD = timedelta(minutes=10)
JOIN_GRACE = timedelta(minutes=30)


def room_name(appt):
    return f"counseling-appt-{appt.pk}"


def join_window(appt):
    return appt.scheduled_at - JOIN_LEAD, appt.end_at + JOIN_GRACE


def refusal(appt, now=None):
    """Why this appointment can't be joined right now, or None if it can."""
    from .models import Appointment

    if appt.status != Appointment.STATUS_CONFIRMED:
        return {
            Appointment.STATUS_PENDING: "Your counsellor hasn't accepted this request yet.",
            Appointment.STATUS_COMPLETED: "This session has ended.",
            Appointment.STATUS_NO_SHOW: "This session has ended.",
        }.get(appt.status, f"This session is {appt.status}.")
    now = now or timezone.now()
    opens, closes = join_window(appt)
    if now < opens:
        return "The room opens 10 minutes before the session starts."
    if now > closes:
        return "This session's time has passed."
    return None


def mint(appt, user, *, as_counselor):
    """Join payload for one side. Caller has already authorised `user`."""
    from livekit.api import AccessToken, VideoGrants
    import json

    side = "counselor" if as_counselor else "student"
    identity = f"counseling-{appt.pk}-{side}-{user.id}"
    name = (appt.counselor.display_name if as_counselor
            else appt.learner_profile.display_name)
    _, closes = join_window(appt)
    ttl = max(closes - timezone.now(), timedelta(minutes=5))

    token = (
        AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_name(name)
        .with_ttl(ttl)
        # Informational only — never an authorization input; a modified
        # client can claim any metadata it likes.
        .with_metadata(json.dumps({
            "role": side, "type": "counseling", "appointment_id": appt.pk,
        }))
        .with_grants(VideoGrants(
            room_join=True, room=room_name(appt),
            can_publish=True, can_subscribe=True, can_publish_data=True,
        ))
    )
    return {
        "token": token.to_jwt(),
        "ws_url": (getattr(settings, "LIVEKIT_URL", None)
                   or getattr(settings, "LIVEKIT_WS_URL", None)
                   or "ws://localhost:7880"),
        "room": room_name(appt),
        "identity": identity,
        "role": side,
        "counterpart": (appt.learner_profile.display_name if as_counselor
                        else appt.counselor.display_name),
        "ends_at": appt.end_at.isoformat(),
        "closes_at": closes.isoformat(),
    }


def stamp_join(appt, *, as_counselor):
    """Record the FIRST entry per side; later re-joins change nothing."""
    from .models import Appointment

    field = "counselor_joined_at" if as_counselor else "student_joined_at"
    Appointment.objects.filter(pk=appt.pk, **{f"{field}__isnull": True}).update(
        **{field: timezone.now()})
