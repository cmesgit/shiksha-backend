"""
skills/cancellation.py — the Skill Dev cancellation and penalty policy.

Every rule lives here so the views, the serializers and the directory all ask
the same questions and can never disagree.

Payment for a Skill Dev session is DIRECT (learner -> teacher, UPI); the
platform never holds the money (views.CreateOrderView). So no rule here moves
money. A "refund" is a request to the teacher plus a record of the learner's
confirmation, and every penalty is about access, not a fee.

Learner
  - Before the teacher confirms: cancel any time, free.
  - Confirmed, outside the teacher's notice window: free; if already paid,
    the teacher is asked to refund.
  - Confirmed, inside the window: allowed, recorded as a LATE cancellation
    (the teacher may keep a payment). One free move to another open slot is
    offered instead, once per session.
  - No-show (teacher-reported): the session counts as held.
  - 3 marks (late cancellations + no-shows) in 30 days pauses new bookings
    for 7 days from the latest mark.

Teacher
  - Cancelling a confirmed session outside the window: allowed; a paid
    session must be refunded.
  - Inside the window, or not turning up (learner-reported): a STRIKE, and a
    paid session must be refunded.
  - 2 strikes in 30 days: "Cancels often" on their profile.
  - 3 strikes in 30 days: hidden from the directory (and so out of paid
    featuring) for 14 days from the latest strike.

An admin can waive any mark (SkillSession.penalty_waived) without erasing the
record of what happened.
"""
from datetime import timedelta

from django.db.models import Count, Max, Q
from django.utils import timezone

from .models import SkillSession

WINDOW = timedelta(days=30)

LEARNER_PAUSE_AT = 3
LEARNER_PAUSE_FOR = timedelta(days=7)

TEACHER_WARN_AT = 2
TEACHER_HIDE_AT = 3
TEACHER_HIDE_FOR = timedelta(days=14)

# How long after the scheduled start a learner must wait before they can say
# the teacher didn't turn up. Long enough that a teacher running a few minutes
# late is not reported; short enough to report while it is still fresh.
TEACHER_NO_SHOW_GRACE = timedelta(minutes=15)

DEFAULT_NOTICE_HOURS = 12

# A confirmed session, or one awaiting the learner's answer to a teacher's
# proposed new time — the original booking still stands in that state.
LIVE_BOOKING = (SkillSession.STATUS_CONFIRMED, SkillSession.STATUS_NEEDS_RECONFIRMATION)
PRE_CONFIRMATION = (SkillSession.STATUS_REQUESTED, SkillSession.STATUS_PENDING_PAYMENT)


def notice_hours(expert):
    return expert.cancel_notice_hours or DEFAULT_NOTICE_HOURS


def notice_deadline(session):
    """The last moment this session can be cancelled without it being late,
    or None when it has no scheduled time."""
    if not session.scheduled_for:
        return None
    return session.scheduled_for - timedelta(hours=notice_hours(session.expert))


def is_late(session, now=None):
    """Inside the teacher's notice window right now. Only meaningful for a
    confirmed booking — a request the teacher never accepted is never late."""
    if session.status not in LIVE_BOOKING:
        return False
    deadline = notice_deadline(session)
    return bool(deadline and (now or timezone.now()) > deadline)


def has_started(session, now=None):
    now = now or timezone.now()
    return bool(session.started_at or (session.scheduled_for and now >= session.scheduled_for))


def can_learner_cancel(session, now=None):
    if session.status in PRE_CONFIRMATION:
        return True
    return session.status in LIVE_BOOKING and not has_started(session, now)


def can_learner_reschedule(session, now=None):
    return (
        session.status == SkillSession.STATUS_CONFIRMED
        and not session.learner_rescheduled
        and not has_started(session, now)
    )


def can_report_teacher_no_show(session, now=None):
    """A booking whose time came and went without the teacher ever opening
    the room. `started_at` is set the moment the teacher starts the class
    (livekit_views), so it is the evidence that they did turn up."""
    now = now or timezone.now()
    if session.teacher_no_show or session.started_at or not session.scheduled_for:
        return False
    if session.status not in (SkillSession.STATUS_CONFIRMED, SkillSession.STATUS_LAPSED):
        return False
    return now >= session.scheduled_for + TEACHER_NO_SHOW_GRACE


def record_penalty(session, party, kind, now=None):
    session.penalty_party = party
    session.penalty_kind = kind
    session.penalty_at = now or timezone.now()
    session.penalty_waived = False
    return ["penalty_party", "penalty_kind", "penalty_at", "penalty_waived"]


# ── Standing ─────────────────────────────────────────────────────────────

def _marks(qs, now):
    return qs.filter(penalty_at__gte=now - WINDOW, penalty_waived=False)


def learner_standing(learner_profile, now=None):
    """{"marks", "limit", "paused_until"} for one learner profile.

    Paused when there are LEARNER_PAUSE_AT or more marks in the last 30 days
    and the latest one is less than 7 days old — so the pause lifts on its own
    7 days after the mark that triggered it."""
    now = now or timezone.now()
    agg = _marks(
        SkillSession.objects.filter(
            learner_profile=learner_profile, penalty_party=SkillSession.PENALTY_LEARNER,
        ),
        now,
    ).aggregate(n=Count("id"), last=Max("penalty_at"))
    n, last = agg["n"] or 0, agg["last"]
    paused_until = None
    if n >= LEARNER_PAUSE_AT and last and last + LEARNER_PAUSE_FOR > now:
        paused_until = last + LEARNER_PAUSE_FOR
    return {"marks": n, "limit": LEARNER_PAUSE_AT, "paused_until": paused_until}


def _teacher_flags(n, last, now):
    hidden_until = None
    if n >= TEACHER_HIDE_AT and last and last + TEACHER_HIDE_FOR > now:
        hidden_until = last + TEACHER_HIDE_FOR
    return {"cancels_often": n >= TEACHER_WARN_AT, "hidden_until": hidden_until}


def teacher_standing(expert, now=None):
    """{"strikes", "warn_at", "hide_at", "cancels_often", "hidden_until"}."""
    now = now or timezone.now()
    agg = _marks(expert.sessions.filter(penalty_party=SkillSession.PENALTY_EXPERT), now).aggregate(
        n=Count("id"), last=Max("penalty_at"),
    )
    n, last = agg["n"] or 0, agg["last"]
    return {"strikes": n, "warn_at": TEACHER_WARN_AT, "hide_at": TEACHER_HIDE_AT,
            **_teacher_flags(n, last, now)}


def annotate_strikes(expert_qs, now=None):
    """Adds `strikes_30d` and `last_strike_at` to an ExpertProfile queryset
    as subqueries — not joins, which would multiply against the listing and
    review joins the directory already makes."""
    from django.db.models import IntegerField, OuterRef, Subquery
    from django.db.models.functions import Coalesce

    now = now or timezone.now()
    strikes = SkillSession.objects.filter(
        expert=OuterRef("pk"), penalty_party=SkillSession.PENALTY_EXPERT,
        penalty_waived=False, penalty_at__gte=now - WINDOW,
    )
    count = (strikes.order_by().values("expert")
             .annotate(n=Count("id")).values("n")[:1])
    latest = strikes.order_by("-penalty_at").values("penalty_at")[:1]
    return expert_qs.annotate(
        strikes_30d=Coalesce(Subquery(count, output_field=IntegerField()), 0),
        last_strike_at=Subquery(latest),
    )


def exclude_hidden(expert_qs, now=None):
    """Drops teachers currently hidden for strikes. Expects annotate_strikes."""
    now = now or timezone.now()
    return expert_qs.exclude(
        strikes_30d__gte=TEACHER_HIDE_AT, last_strike_at__gt=now - TEACHER_HIDE_FOR,
    )


def cancels_often(expert, now=None):
    """For a serializer: reads the annotation when present, else queries."""
    n = getattr(expert, "strikes_30d", None)
    if n is None:
        return teacher_standing(expert, now)["cancels_often"]
    return n >= TEACHER_WARN_AT


# ── What a client needs to draw the buttons ─────────────────────────────

def learner_view(session, now=None):
    """Policy fields for one session, from the learner's side. The client
    renders these; it never recomputes a window or a deadline itself."""
    now = now or timezone.now()
    deadline = notice_deadline(session)
    return {
        "notice_hours":        notice_hours(session.expert),
        "free_cancel_until":   deadline if session.status in LIVE_BOOKING else None,
        "late_if_cancelled":   is_late(session, now),
        "can_cancel":          can_learner_cancel(session, now),
        "can_reschedule":      can_learner_reschedule(session, now),
        "can_report_no_show":  can_report_teacher_no_show(session, now),
        "cancelled_by":        session.cancelled_by or None,
        "cancel_reason":       session.cancel_reason or "",
        "late_cancel":         session.late_cancel,
        "teacher_no_show":     session.teacher_no_show,
        "refund_due":          session.refund_due,
        "refund_received_at":  session.refund_received_at,
    }


def teacher_view(session, now=None):
    now = now or timezone.now()
    return {
        "notice_hours":       notice_hours(session.expert),
        "late_if_cancelled":  is_late(session, now),
        "cancelled_by":       session.cancelled_by or None,
        "cancel_reason":      session.cancel_reason or "",
        "late_cancel":        session.late_cancel,
        "teacher_no_show":    session.teacher_no_show,
        "refund_due":         session.refund_due,
        "refund_received_at": session.refund_received_at,
        "strike":             (session.penalty_party == SkillSession.PENALTY_EXPERT
                               and not session.penalty_waived),
    }
