"""Private session (one-to-one tutoring) API views.

URLs are in sessions_app/urls.py. The life of a session:

1. A student requests a slot with a teacher (`request_session`). The slot
   must fit the teacher's weekly availability.
2. The teacher accepts, declines or proposes a new time. A proposed time
   must be confirmed or declined by the student.
3. The teacher starts the session and both join the LiveKit room.
4. The session ends and moves to history.

Each change writes a durable notification and pushes a real-time update
(`_emit_session_notification`, `_broadcast_session_update`). Group sessions
are in group_session_views.py.
"""
from django.utils.timezone import make_aware
from datetime import datetime, timedelta
import logging

from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.auth_flow import get_active_profile
from sessions_app.services.private_token import generate_private_token

from .models import (
    PrivateSession,
    SessionParticipant,
    SessionRescheduleHistory,
    ChatMessage,
    PrivateSessionReview,
    PrivateSessionNote,
)
from .permissions import IsStudent
from accounts.permissions import IsTeacherContext
from .serializers import (
    PrivateSessionReviewSerializer,
    PrivateSessionNoteSerializer,
    SessionListSerializer,
    PrivateSessionSerializer,
    SessionRequestSerializer,
    ChatMessageSerializer,
    get_user_name,
)

User = get_user_model()
logger = logging.getLogger(__name__)


# Maps session status → (recipient_fn, message_fn)
# recipient_fn(session) → User object to notify
# message_fn(session)   → notification title string
_SESSION_NOTIFICATIONS = {
    "approved": [
        lambda s: (
            s.requested_by, f"✅ Your {s.subject} session was approved by {get_user_name(s.teacher)}"),
    ],
    "declined": [
        lambda s: (s.requested_by, f"❌ Your {s.subject} session was declined"),
    ],
    "needs_reconfirmation": [
        lambda s: (
            s.requested_by, f"📅 {get_user_name(s.teacher)} rescheduled your {s.subject} session"),
    ],
    # "cancelled" is handled specially in _push_session_bell — who gets
    # notified depends on WHO cancelled, not just the resulting status.
    "ongoing": [
        lambda s: (s.requested_by,
                   f"🔴 Your {s.subject} session is now live — join now!"),
    ],
    "completed": [
        lambda s: (s.requested_by, f"✔ Your {s.subject} session has ended"),
    ],
    "withdrawn": [
        lambda s: (
            s.teacher, f"↩ Student withdrew from the {s.subject} session"),
    ],
}


# Durable-notification spec for the private-session lifecycle.
#
# Until now this lifecycle was Activity + a fire-and-forget WS frame ONLY,
# so an approval that landed while the student was offline simply vanished
# — while the Skill Dev equivalent (skills/notifications.py) wrote a full
# durable row. That asymmetry is why the bell looked skill-dominated.
#
# Keyed by the same (status, cancelled_by) the Activity rules above use, so
# the two layers cannot disagree about WHICH events fire. The recipient is
# deliberately NOT re-derived here — _push_session_bell passes in whatever
# it already resolved, the same discipline skills/notifications.py uses.
_SESSION_VERBS = {
    "approved":             "session.approved",
    "declined":             "session.declined",
    "needs_reconfirmation": "session.rescheduled",
    "cancelled":            "session.cancelled",
    # "ongoing"/"completed"/"withdrawn" stay Activity-only on purpose: they
    # are in-the-moment/aftermath states with no policy row in
    # notifications/policy.py, so notify() would classify them as an unknown
    # verb and route channels by fallback. Add a policy row first if these
    # ever need to survive being offline.
}

# The learner and teacher both land on their side's session list. Neither
# app has a per-private-session detail route (unlike Skill Dev's
# /skill-dev/sessions/:id), which is why these are list URLs rather than
# deep links — see notifications/tasks.py, which already uses exactly these
# two paths for the private-session reminder sweep.
_PRIVATE_LEARNER_LINK = "/private-sessions"
_PRIVATE_TEACHER_LINK = "/teacher/private-sessions"


def _notify_session_requested(session, actor=None):
    """Durable notification to the TEACHER that a session was requested.

    Separate from _emit_session_notification because that one is keyed on a
    status TRANSITION and is driven by _push_session_bell's Activity ledger;
    "pending" is the session's initial state, so it never passes through
    there. push_ws defaults to True here — unlike every other call site in
    this module there is no pre-existing bell frame for this event to
    collide with, so notify()'s own frame is the only live signal.
    """
    try:
        from notifications.services import notify

        tp_id = getattr(getattr(session.teacher, "teacher_profile", None), "id", None)
        learner_name = get_user_name(session.requested_by)
        notify(
            recipient=session.teacher,
            actor=actor,
            verb="session.requested",
            title=f"📩 {learner_name} requested a {session.subject} session",
            link_url=_PRIVATE_TEACHER_LINK,
            payload={"session_id": str(session.id), "kind": "private_session"},
            audience_identity=f"T:{tp_id}" if tp_id else "",
        )
    except Exception:
        logger.exception("sessions_app: request notify failed (session=%s)",
                         session.id)


def _emit_session_notification(session, recipient, title, is_learner_side,
                               cancelled_by=None):
    """Write the durable Notification for a private-session transition.

    Additive: the Activity row and WS frame are unchanged and still drive
    the live bell. push_ws=False because the caller already pushed a frame
    for this same event — two frames would render as two bell items (they
    carry different ids, so the id-dedupe can't collapse them).
    """
    verb = _SESSION_VERBS.get(session.status)
    if not verb:
        return
    try:
        from notifications.services import notify

        if is_learner_side:
            link_url = _PRIVATE_LEARNER_LINK
            identity = (f"L:{session.learner_profile_id}"
                        if session.learner_profile_id else "")
            learner_profile = session.learner_profile
        else:
            link_url = _PRIVATE_TEACHER_LINK
            tp_id = getattr(getattr(session.teacher, "teacher_profile", None), "id", None)
            identity = f"T:{tp_id}" if tp_id else ""
            learner_profile = None

        # The actor is whoever caused the transition. Passing it lets
        # notify()'s self-notify guard drop a row aimed at the person who
        # performed the action.
        actor = None
        if session.status == "cancelled":
            actor = session.teacher if cancelled_by == "teacher" else (
                session.requested_by if cancelled_by == "student" else None)

        notify(
            recipient=recipient,
            actor=actor,
            verb=verb,
            title=title,
            link_url=link_url,
            payload={"session_id": str(session.id), "kind": "private_session"},
            audience_identity=identity,
            learner_profile=learner_profile,
            push_ws=False,
        )
    except Exception:
        logger.exception("sessions_app: durable notify failed (session=%s)",
                         session.id)


def _push_session_bell(session, cancelled_by=None):
    """
    Create Activity records and push WS bell notifications for a
    private session status change. Only notifies the relevant party
    (not the actor who triggered the change).
    """
    try:
        from activity.models import Activity
        from django.contrib.contenttypes.models import ContentType
        from livestream.services.notifications import push_ws_notification
        import datetime

        if session.status == "cancelled":
            # Who gets notified depends on who cancelled — a static status
            # → recipient mapping can't tell student-cancel from
            # teacher-cancel, since both set the same "cancelled" status.
            if cancelled_by == "teacher":
                rules = [lambda s: (
                    s.requested_by,
                    f"❌ {get_user_name(s.teacher)} cancelled the {s.subject} session",
                )]
            elif cancelled_by == "student":
                rules = [lambda s: (
                    s.teacher,
                    f"❌ {get_user_name(s.requested_by)} cancelled the {s.subject} session",
                )]
            else:
                rules = []
        else:
            rules = _SESSION_NOTIFICATIONS.get(session.status, [])
        content_type = ContentType.objects.get_for_model(session)
        scheduled_dt = datetime.datetime.combine(
            session.scheduled_date,
            session.scheduled_time,
        )
        # datetime.combine() returns a naive datetime; saving it straight
        # into an aware due_date field silently interprets it as UTC,
        # shifting the notification time by 5.5h (IST offset) — a full
        # calendar day near IST midnight. Same guard as the group-session
        # sibling (group_session_views.py's _notify_user).
        if timezone.is_naive(scheduled_dt):
            scheduled_dt = timezone.make_aware(scheduled_dt)

        for rule in rules:
            recipient, title = rule(session)
            if not recipient or not title:
                continue

            # recipient is always either the learner side (requested_by) or
            # the teacher — tag audience/learner_profile accordingly so this
            # row is scoped to the right dashboard identity and (for the
            # learner side) the right sibling profile on a multi-profile
            # account. Omitting these left both fields at their LEARNER/NULL
            # defaults even for teacher-directed rows, which is both a wrong
            # audience tag and a "visible to every profile" leak.
            is_learner_side = recipient.id == session.requested_by_id
            audience = Activity.AUDIENCE_LEARNER if is_learner_side else Activity.AUDIENCE_TEACHER
            learner_profile = session.learner_profile if is_learner_side else None

            # get_or_create avoids duplicate bell entries on retries
            activity, created = Activity.objects.get_or_create(
                user=recipient,
                type=Activity.TYPE_SESSION,
                content_type=content_type,
                object_id=session.id,
                title=title,
                defaults={
                    "subject_name": session.subject,
                    "due_date": scheduled_dt,
                    "audience": audience,
                    "learner_profile": learner_profile,
                },
            )

            if created:
                # Inside the `created` guard on purpose: get_or_create is
                # already this layer's "is this a NEW real event" ledger, so
                # a retried transition can't spend a second email or SMS.
                _emit_session_notification(
                    session, recipient, title, is_learner_side,
                    cancelled_by=cancelled_by)
                push_ws_notification(recipient.id, {
                    "type": "SESSION",
                    "title": title,
                    "subject_name": session.subject,
                    "id": str(session.id),
                    "is_read": False,
                    "created_at": activity.created_at.isoformat(),
                    # frontend uses this to navigate to /private-sessions
                    "is_private_session": True,
                    # Lets the track-scoped bell drop this frame when the
                    # user is looking at Skill Dev. Without it the row has
                    # no track and is treated as cross-track (shown in
                    # BOTH bells), which is exactly the leak the scoping
                    # was added to stop.
                    "track": "academy",
                })
    except Exception:
        pass  # never let bell errors break the main response


def _broadcast_session_update(session, cancelled_by=None):
    """
    1. Push real-time session_update to all participants (drives card refresh).
    2. Push bell notification to the relevant recipient (drives notification bell).
    """
    # ── 1. Real-time card refresh ──────────────────────────────
    channel_layer = get_channel_layer()
    if channel_layer:
        from .serializers import SessionListSerializer
        data = SessionListSerializer(session).data

        user_ids = {str(session.teacher_id), str(session.requested_by_id)}
        for p in session.participants.values_list("user_id", flat=True):
            user_ids.add(str(p))

        for uid in user_ids:
            try:
                async_to_sync(channel_layer.group_send)(
                    f"user_{uid}",
                    {"type": "session_update", "data": data},
                )
            except Exception:
                pass

    # ── 2. Notification bell ───────────────────────────────────
    _push_session_bell(session, cancelled_by=cancelled_by)


def _session_qs():
    """Base queryset with all relations needed by SessionListSerializer."""
    return PrivateSession.objects.select_related(
        "teacher",
        "requested_by",
        "learner_profile",
    )


_NO_PROFILE = Response(
    {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
    status=status.HTTP_403_FORBIDDEN,
)


def _owned_by_profile(user, learner):
    """Sessions the given learner profile booked on this account.

    Dual-keyed on (requested_by=account, learner_profile). Legacy rows created
    before per-profile attribution have learner_profile=NULL; surface those only
    to the account's DEFAULT profile so nothing disappears before the backfill
    runs (mirrors the learner_profile__isnull fallbacks in courses/views.py).
    """
    q = Q(requested_by=user, learner_profile=learner)
    if getattr(learner, "is_default", False):
        q |= Q(requested_by=user, learner_profile__isnull=True)
    return q


def _get_owned_session(request, session_id):
    """Fetch a session the ACTIVE learner profile owns, or an error Response.

    Returns (session, None) on success or (None, Response) so a sibling on the
    same account can no longer cancel / reconfirm another child's session.
    """
    learner = get_active_profile(request)
    if learner is None:
        return None, _NO_PROFILE
    try:
        session = _session_qs().get(_owned_by_profile(request.user, learner), pk=session_id)
    except PrivateSession.DoesNotExist:
        return None, Response(
            {"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND
        )
    return session, None


# ===================================================================
# TEACHER — weekly availability for private-session requests
# ===================================================================

@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def teacher_availability(request):
    """GET → {"Mon": ["09:00", …], …}; POST the same shape to replace it.

    The teacher page (PrivateSessionAvailability.jsx) called this route for
    months while it did not exist — every save 404'd and the page still
    said "saved". An empty selection removes the restriction entirely.
    """
    from accounts.models import TeacherAvailability as TA

    if request.method == "GET":
        row = TA.objects.filter(teacher=request.user).first()
        return Response(row.slots if row else {})

    data = request.data if isinstance(request.data, dict) else None
    if data is None:
        return Response({"error": "Expected an object of day → hours."}, status=400)
    clean = {}
    for day, hours in data.items():
        if day not in TA.DAYS:
            return Response({"error": f"Unknown day: {day}"}, status=400)
        if not isinstance(hours, list) or any(h not in TA.HOURS for h in hours):
            return Response({"error": f"Invalid hours for {day}."}, status=400)
        if hours:
            clean[day] = sorted(set(hours))
    TA.objects.update_or_create(teacher=request.user, defaults={"slots": clean})
    return Response(clean)


def _availability_error(teacher, date, time, duration):
    """None if the teacher takes this slot, else a student-facing message."""
    from accounts.models import TeacherAvailability as TA
    row = TA.objects.filter(teacher=teacher).first()
    if row is None or row.covers(date, time, duration):
        return None
    hours = row.describe_day(date)
    day = date.strftime("%A")
    if not hours:
        return f"This teacher doesn't take private sessions on {day}s. Please pick another day."
    return (f"This teacher isn't available at that time. On {day}s they take "
            f"sessions starting at: {hours} (each slot is one hour).")


# ===================================================================
# STUDENT ENDPOINTS
# ===================================================================


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsStudent])
def request_session(request):
    learner = get_active_profile(request)
    if learner is None:
        return _NO_PROFILE

    ser = SessionRequestSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    d = ser.validated_data

    from courses.models import Subject, TeachingAssignment

    try:
        subject_obj = Subject.objects.get(id=d["subject_id"])
    except Subject.DoesNotExist:
        return Response({"error": "Invalid subject"}, status=400)

    if not TeachingAssignment.objects.filter(
        subject=subject_obj,
        teacher_id=d["teacher_id"],
        is_active=True,
    ).exists():
        return Response(
            {"error": "Teacher does not teach this subject"},
            status=400
        )

    try:
        teacher = User.objects.get(pk=d["teacher_id"])
    except User.DoesNotExist:
        return Response({"error": "Teacher not found"}, status=404)

    unavailable = _availability_error(
        teacher, d["scheduled_date"], d["scheduled_time"], d["duration_minutes"])
    if unavailable:
        return Response({"error": unavailable}, status=400)

    with transaction.atomic():
        session = PrivateSession.objects.create(
            teacher=teacher,
            requested_by=request.user,
            learner_profile=learner,
            subject=subject_obj.name,
            scheduled_date=d["scheduled_date"],
            scheduled_time=d["scheduled_time"],
            duration_minutes=d["duration_minutes"],
            session_type=d["session_type"],
            group_strength=d["group_strength"],
            notes=d.get("notes", ""),
            status="pending",
        )

        # Always add the requesting student as participant
        SessionParticipant.objects.create(
            session=session,
            user=request.user,
            role="student",
            status="accepted"
        )

        # Add any additional group students
        for student_id in d.get("student_ids", []):
            try:
                student = User.objects.get(pk=student_id)
                SessionParticipant.objects.get_or_create(
                    session=session,
                    user=student,
                    defaults={"role": "student",
                              "status": "pending"},

                )
            except User.DoesNotExist:
                pass

    # Tell the teacher a request is waiting.
    #
    # This lifecycle had NO notification of any kind — not an Activity row,
    # not a WS frame, nothing. _push_session_bell only covers transitions
    # OUT of "pending", so until a teacher happened to open
    # /teacher/private-sessions they had no idea a student was waiting on
    # them. Emitted outside the atomic block so a notification failure can
    # never roll back the booking itself.
    _notify_session_requested(session, actor=request.user)

    return Response(
        PrivateSessionSerializer(session).data,
        status=201
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsStudent])
def student_sessions(request):
    """
    Return student's sessions filtered by tab query param.
    ?tab=scheduled  → approved / ongoing / needs_reconfirmation
    ?tab=requests   → pending
    ?tab=history    → completed / cancelled / declined / expired / withdrawn / no_show
    ?search=keyword → filter by subject, teacher name, or student name
    """
    tab = request.query_params.get("tab", "scheduled")
    search = request.query_params.get("search", "").strip()
    user = request.user

    learner = get_active_profile(request)
    if learner is None:
        return _NO_PROFILE

    # Sessions this profile booked (dual-keyed), OR group sessions ANOTHER
    # account invited this account to. The booker is also stored as a
    # participant, so the participant branch must exclude self-booked rows —
    # otherwise it re-broadens to every session on the account and defeats the
    # per-profile scoping. External invites target an account (not a profile),
    # so they remain account-level by nature (see SessionParticipant follow-up).
    qs = _session_qs().filter(
        _owned_by_profile(user, learner)
        | (Q(participants__user=user) & ~Q(requested_by=user))
    ).distinct()

    if tab == "scheduled":
        qs = qs.filter(
            status__in=["approved", "ongoing", "needs_reconfirmation"])
    elif tab == "requests":
        qs = qs.filter(status="pending")
    elif tab == "history":
        qs = qs.filter(
            status__in=[
                "completed", "cancelled", "declined", "expired",
                "withdrawn", "teacher_no_show", "student_no_show",
            ]
        )

    if search:
        qs = qs.filter(
            Q(subject__icontains=search)
            | Q(teacher__learner_profiles__full_name__icontains=search)
            | Q(teacher__username__icontains=search)
            | Q(requested_by__learner_profiles__full_name__icontains=search)
            | Q(requested_by__username__icontains=search)
        ).distinct()

    return Response(SessionListSerializer(qs, many=True).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsStudent])
def cancel_session(request, session_id):
    """Student cancels a pending or approved session they requested."""
    session, err = _get_owned_session(request, session_id)
    if err:
        return err

    if session.status not in ("pending", "approved", "needs_reconfirmation"):
        return Response(
            {"error": f"Cannot cancel a session with status '{session.status}'."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    session.status = "cancelled"
    session.cancel_reason = request.data.get("reason", "")
    session.save()
    _broadcast_session_update(session, cancelled_by="student")
    return Response(PrivateSessionSerializer(session).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsStudent])
def confirm_reschedule(request, session_id):
    """Student confirms a teacher's reschedule proposal."""
    session, err = _get_owned_session(request, session_id)
    if err:
        return err

    if session.status != "needs_reconfirmation":
        return Response(
            {"error": "Session is not awaiting reconfirmation."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    session.scheduled_date = session.rescheduled_date
    session.scheduled_time = session.rescheduled_time
    session.rescheduled_date = None
    session.rescheduled_time = None
    session.status = "approved"
    session.save()
    _broadcast_session_update(session)
    return Response(PrivateSessionSerializer(session).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsStudent])
def decline_reschedule(request, session_id):
    """Student declines a teacher's reschedule proposal → session is declined."""
    session, err = _get_owned_session(request, session_id)
    if err:
        return err

    if session.status != "needs_reconfirmation":
        return Response(
            {"error": "Session is not awaiting reconfirmation."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    session.status = "declined"
    session.decline_reason = request.data.get(
        "reason", "Student declined reschedule.")
    session.save()
    _broadcast_session_update(session)
    return Response(PrivateSessionSerializer(session).data)

@api_view(["POST"])
@permission_classes([IsAuthenticated, IsStudent])
def accept_invite(request, session_id):
    try:
        participant = SessionParticipant.objects.get(
            session_id=session_id,
            user=request.user
        )
    except SessionParticipant.DoesNotExist:
        return Response({"error": "Not a participant"}, status=404)

    participant.status = "accepted"
    participant.save()

    _broadcast_session_update(participant.session)

    return Response({"message": "Accepted"})

@api_view(["POST"])
@permission_classes([IsAuthenticated, IsStudent])
def decline_invite(request, session_id):
    try:
        participant = SessionParticipant.objects.get(
            session_id=session_id,
            user=request.user
        )
    except SessionParticipant.DoesNotExist:
        return Response({"error": "Not a participant"}, status=404)

    participant.status = "declined"
    participant.save()

    _broadcast_session_update(participant.session)

    return Response({"message": "Declined"})


# ===================================================================
# TEACHER ENDPOINTS
# ===================================================================


def _apply_search(qs, search):
    """Apply search filter across subject, teacher name, and student name."""
    if not search:
        return qs
    return qs.filter(
        Q(subject__icontains=search)
        | Q(teacher__learner_profiles__full_name__icontains=search)
        | Q(teacher__username__icontains=search)
        | Q(requested_by__learner_profiles__full_name__icontains=search)
        | Q(requested_by__username__icontains=search)
    ).distinct()


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def teacher_sessions(request):
    """Teacher's approved / ongoing sessions."""
    search = request.query_params.get("search", "").strip()
    qs = _session_qs().filter(
        teacher=request.user, status__in=["approved", "ongoing"]
    )
    qs = _apply_search(qs, search)
    return Response(SessionListSerializer(qs, many=True).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def teacher_requests(request):
    """Pending requests awaiting teacher action."""
    search = request.query_params.get("search", "").strip()
    qs = _session_qs().filter(teacher=request.user, status="pending")
    qs = _apply_search(qs, search)
    return Response(SessionListSerializer(qs, many=True).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def teacher_history(request):
    """Teacher's completed / cancelled / declined sessions."""
    search = request.query_params.get("search", "").strip()
    qs = _session_qs().filter(
        teacher=request.user,
        status__in=[
            "completed", "cancelled", "declined", "expired",
            "withdrawn", "teacher_no_show", "student_no_show",
        ],
    )
    qs = _apply_search(qs, search)
    return Response(SessionListSerializer(qs, many=True).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def accept_request(request, session_id):
    """Teacher accepts a pending session request."""
    try:
        session = PrivateSession.objects.get(
            pk=session_id, teacher=request.user)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if session.status != "pending":
        return Response(
            {"error": "Only pending requests can be accepted."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    new_date = request.data.get("scheduled_date")
    new_time = request.data.get("scheduled_time")
    if new_date:
        session.scheduled_date = new_date
    if new_time:
        session.scheduled_time = new_time

    session.status = "approved"
    session.save()
    _broadcast_session_update(session)
    return Response(PrivateSessionSerializer(session).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def decline_request(request, session_id):
    """Teacher declines a pending session request."""
    try:
        session = PrivateSession.objects.get(
            pk=session_id, teacher=request.user)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if session.status != "pending":
        return Response(
            {"error": "Only pending requests can be declined."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    session.status = "declined"
    session.decline_reason = request.data.get("reason", "")
    session.save()
    _broadcast_session_update(session)
    return Response(PrivateSessionSerializer(session).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def reschedule_request(request, session_id):
    """Teacher proposes a new date/time for a pending or approved session."""
    try:
        session = PrivateSession.objects.get(
            pk=session_id, teacher=request.user)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if session.status not in ("pending", "approved"):
        return Response(
            {"error": "Cannot reschedule a session with this status."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    new_date = request.data.get("scheduled_date")
    new_time = request.data.get("scheduled_time")
    reason = request.data.get("reason", "")

    if not new_date or not new_time:
        return Response(
            {"error": "scheduled_date and scheduled_time are required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    SessionRescheduleHistory.objects.create(
        session=session,
        proposed_by=request.user,
        original_date=session.scheduled_date,
        original_time=session.scheduled_time,
        proposed_date=new_date,
        proposed_time=new_time,
        reason=reason,
    )

    session.rescheduled_date = new_date
    session.rescheduled_time = new_time
    session.reschedule_reason = reason
    session.status = "needs_reconfirmation"
    session.save()
    _broadcast_session_update(session)
    return Response(PrivateSessionSerializer(session).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def teacher_cancel_session(request, session_id):
    """Teacher cancels a pending, approved, or needs_reconfirmation session."""
    try:
        session = PrivateSession.objects.get(
            pk=session_id, teacher=request.user)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if session.status not in ("pending", "approved", "needs_reconfirmation"):
        return Response(
            {"error": f"Cannot cancel a session with status '{session.status}'."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    session.status = "cancelled"
    session.cancel_reason = request.data.get("reason", "Cancelled by teacher.")
    session.save()
    _broadcast_session_update(session, cancelled_by="teacher")
    return Response(PrivateSessionSerializer(session).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def start_session(request, session_id):
    """Teacher starts an approved session."""
    try:
        session = PrivateSession.objects.get(
            pk=session_id, teacher=request.user)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if session.status != "approved":
        return Response(
            {"error": "Only approved sessions can be started."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    
    # Pending invitees are deliberately LEFT PENDING.
    #
    # This used to auto-decline them the instant the teacher hit Start, and
    # the join gate below only admits `accepted` — so an invited student who
    # hadn't got round to clicking Accept was permanently locked out of a
    # session that was already running, and told "You are not a participant in
    # this session", wording that reads as though they were never invited at
    # all. There was no way back in: accept_invite can't help once the session
    # is ongoing. Starting a class is not a decision about who was invited, so
    # it no longer silently makes one; the join gate accepts pending invitees
    # instead.

    session.status = "ongoing"
    session.room_name = f"private_{session.id}"
    session.started_at = timezone.now()
    session.active_connections = 0
    session.all_left_at = None
    session.save()
    _broadcast_session_update(session)
    return Response(PrivateSessionSerializer(session).data)


def _end_session_internal(session, reason="ended"):
    """Mark a session as completed and clean up."""
    if session.status != "ongoing":
        return False

    session.status = "completed"
    session.ended_at = timezone.now()
    session.save()

    ChatMessage.objects.filter(session=session).delete()

    # Actually end the CALL, not just the database row. Without this the
    # LiveKit room stayed open and everyone still connected kept publishing
    # media until their token expired (60 min here) — so the UI said the
    # session was over and the chat history vanished while the video call
    # carried on. Best-effort: a room that never existed, or that LiveKit has
    # already reaped, is not a reason to fail ending the session.
    try:
        from livestream.services.room_admin import close_room
        if session.room_name:
            close_room(session.room_name)
    except Exception:
        logger.warning("private session %s: close_room failed", session.id,
                       exc_info=True)

    logger.info("Session %s %s (reason: %s)", session.id, "completed", reason)
    return True


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsTeacherContext])
def end_session(request, session_id):
    """Teacher ends an ongoing session."""
    try:
        session = PrivateSession.objects.get(
            pk=session_id, teacher=request.user)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if session.status != "ongoing":
        return Response(
            {"error": "Only ongoing sessions can be ended."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    _end_session_internal(session, reason="teacher_ended")
    _broadcast_session_update(session)
    return Response(PrivateSessionSerializer(session).data)


# ===================================================================
# SHARED ENDPOINTS
# ===================================================================


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def session_detail(request, session_id):
    """Return full session detail. Accessible by teacher, student, or participant."""
    try:
        session = PrivateSession.objects.select_related(
            "teacher",
            "requested_by",
        ).prefetch_related("participants__user").get(pk=session_id)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    user = request.user
    is_involved = (
        session.teacher == user
        or session.requested_by == user
        or session.participants.filter(user=user, status="accepted").exists()
    )
    if not is_involved:
        return Response(
            {"error": "You do not have access to this session."},
            status=status.HTTP_403_FORBIDDEN,
        )

    return Response(PrivateSessionSerializer(session).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def join_private_session(request, session_id):
    """Get a LiveKit token to join a private session."""
    try:
        session = PrivateSession.objects.get(pk=session_id)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    user = request.user

    is_teacher = (session.teacher == user)
    is_student = (
        session.requested_by == user
        # `pending` counts: an invitee who simply hadn't clicked Accept before
        # the teacher started was previously refused outright. Turning up IS
        # accepting. `declined` is still excluded — that is a real answer.
        or session.participants.filter(
            user=user,
            status__in=["accepted", "pending"],
        ).exists()
    )

    if not is_teacher and not is_student:
        return Response(
            {"error": "You are not a participant in this session."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if session.status != "ongoing":
        return Response(
            {"error": "Session is not currently ongoing."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not session.room_name:
        return Response(
            {"error": "No room has been created for this session yet."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    display_name = get_user_name(user)

    try:
        token = generate_private_token(
            user=user,
            session=session,
            display_name=display_name,
        )
    except Exception:
        logger.exception("LiveKit token generation failed for private session")
        return Response({"detail": "LiveKit error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    participant = session.participants.filter(user=user).first()
    if participant and not participant.joined_at:
        participant.joined_at = timezone.now()
        participant.save(update_fields=["joined_at"])

    return Response({
        "livekit_url": settings.LIVEKIT_URL,
        "token": token,
        "room": session.room_name,
        "role": "TEACHER" if is_teacher else "STUDENT",
    })


# ===================================================================
# CHAT ENDPOINTS
# ===================================================================


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def session_chat_messages(request, session_id):
    """Retrieve all chat messages for a private session."""
    try:
        session = PrivateSession.objects.get(pk=session_id)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    user = request.user
    is_involved = (
        session.teacher == user
        or session.requested_by == user
        or session.participants.filter(user=user, status="accepted").exists()
    )
    if not is_involved:
        return Response({"error": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

    messages = ChatMessage.objects.filter(
        session=session
    ).order_by("created_at")[:200]
    return Response(ChatMessageSerializer(messages, many=True).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def send_chat_message(request, session_id):
    """Send a chat message in a private session."""
    try:
        session = PrivateSession.objects.get(pk=session_id)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    user = request.user
    is_teacher = (session.teacher == user)
    is_student = (
        session.requested_by == user
        or session.participants.filter(user=user, status="accepted").exists()
    )

    if not is_teacher and not is_student:
        return Response({"error": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

    if session.status != "ongoing":
        return Response({"error": "Chat is only available for active sessions."}, status=status.HTTP_400_BAD_REQUEST)

    message_text = request.data.get("message", "").strip()
    if not message_text:
        return Response({"error": "Message cannot be empty."}, status=status.HTTP_400_BAD_REQUEST)

    display_name = get_user_name(user)
    role = "teacher" if is_teacher else "student"

    chat_msg = ChatMessage.objects.create(
        session=session,
        sender=user,
        sender_name=display_name,
        sender_role=role,
        message=message_text,
    )

    serialized = ChatMessageSerializer(chat_msg).data
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        f"private_session_chat_{session_id}",
        {
            "type": "chat_message",
            "data": serialized,
        },
    )

    return Response(serialized, status=status.HTTP_201_CREATED)


# ==========================================================
# REVIEW + NOTES
# ==========================================================


def _is_private_session_participant(session, user):
    return (
        session.teacher == user
        or session.requested_by == user
        or session.participants.filter(user=user, status="accepted").exists()
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def submit_private_session_review(request, session_id):
    """POST <session_id>/review/ — 1-5 star rating + optional description,
    submitted from the end-call review modal shown whenever a participant
    leaves the call. Not gated on session.status == "completed": a
    participant stepping out (teacher's plain Leave, distinct from the
    explicit End Session action) is a normal path here, and their review
    reflects their own experience up to that point. Resubmitting overwrites
    via update_or_create rather than erroring on the unique constraint.
    """
    try:
        session = PrivateSession.objects.get(pk=session_id)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if not _is_private_session_participant(session, request.user):
        return Response({"error": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

    serializer = PrivateSessionReviewSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    review, _ = PrivateSessionReview.objects.update_or_create(
        session=session,
        user=request.user,
        defaults=serializer.validated_data,
    )

    return Response(PrivateSessionReviewSerializer(review).data, status=status.HTTP_201_CREATED)


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def private_session_notes(request, session_id):
    """GET/PATCH <session_id>/notes/ — the requesting user's own private
    notes for this session (never another participant's). PATCH upserts via
    update_or_create so the in-call Notes panel can autosave.
    """
    try:
        session = PrivateSession.objects.get(pk=session_id)
    except PrivateSession.DoesNotExist:
        return Response({"error": "Session not found."}, status=status.HTTP_404_NOT_FOUND)

    if not _is_private_session_participant(session, request.user):
        return Response({"error": "Not a participant."}, status=status.HTTP_403_FORBIDDEN)

    if request.method == "GET":
        note = PrivateSessionNote.objects.filter(session=session, user=request.user).first()
        return Response(
            PrivateSessionNoteSerializer(note).data if note else {"content": "", "updated_at": None}
        )

    serializer = PrivateSessionNoteSerializer(data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)

    note, _ = PrivateSessionNote.objects.update_or_create(
        session=session,
        user=request.user,
        defaults=serializer.validated_data,
    )

    return Response(PrivateSessionNoteSerializer(note).data)


# ==========================================================
# Subject → available teachers
# ==========================================================


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def subject_teachers(request, subject_id):
    """Get teachers for a subject. Optional: filters out busy teachers."""
    from courses.models import Subject, TeachingAssignment
    from courses.services import may_view_subject_directory

    # Same course-membership gate as subject_students above. Teacher names are
    # less sensitive than a student roster, but this is the third fork of the
    # same directory lookup and the last one still on IsAuthenticated alone —
    # leaving it open would keep the pattern that produced the roster leak.
    # Both real callers already satisfy it: a learner requesting a private
    # session is enrolled, and a host inviting a co-teacher teaches the subject.
    subject = Subject.objects.select_related("course").filter(pk=subject_id).first()
    if subject is None:
        return Response({"error": "Subject not found"}, status=404)
    if not may_view_subject_directory(request, subject):
        return Response(
            {"detail": "You are not part of this course."},
            status=status.HTTP_403_FORBIDDEN,
        )

    date = request.query_params.get("date")
    time = request.query_params.get("time")
    duration = int(request.query_params.get("duration", 60))

    qs = TeachingAssignment.objects.filter(
        subject_id=subject_id, is_active=True,
    ).select_related("teacher")

    if date and time:
        try:
            start = make_aware(datetime.strptime(
                f"{date} {time}", "%Y-%m-%d %H:%M"))
            end = start + timedelta(minutes=duration)

            busy_teachers = PrivateSession.objects.filter(
                status__in=["approved", "ongoing"],
                scheduled_date=date
            ).values_list("teacher_id", flat=True)

            qs = qs.exclude(teacher_id__in=busy_teachers)

            from accounts.models import TeacherAvailability as TA
            unavailable = [
                row.teacher_id for row in TA.objects.filter(
                    teacher_id__in=qs.values("teacher_id"))
                if not row.covers(start.date(), start.time(), duration)
            ]
            qs = qs.exclude(teacher_id__in=unavailable)

        except Exception:
            pass

    # One row per TEACHER, not per assignment. A subject normally carries a
    # course-wide AND a batch-scoped row for the same teacher, so listing rows
    # showed every teacher twice. TeachingAssignment.teacher is also SET_NULL
    # and active rows with nobody in them exist on prod (NEET Preparation →
    # Biology), where `st.teacher.id` raised AttributeError → 500.
    data, seen = [], set()
    for st in qs.filter(teacher__isnull=False):
        if st.teacher_id in seen:
            continue
        seen.add(st.teacher_id)
        data.append({
            "id": str(st.teacher.id),
            "name": get_user_name(st.teacher),
        })

    return Response(data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def subject_students(request, subject_id):
    """
    Return all students enrolled in the course that owns this subject.
    Excludes the requesting user (they're already the session host).
    Supports ?q=search for name/student_id filtering.
    """
    from courses.models import Subject
    from courses.services import may_view_subject_directory
    from enrollments.models import Enrollment

    q = request.query_params.get("q", "").strip()

    # IsAuthenticated alone used to be the whole gate, which made this an
    # enumerable roster dump. The rule is shared with courses' own roster view
    # (courses.services.may_view_subject_directory) precisely because this
    # endpoint began life as an ungated fork of it — see that docstring.
    # Unlike courses.SubjectStudentsView this one is NOT teacher-only: learners
    # call it to invite classmates to a group session (see
    # groupSessionService.getCourseStudents), which is why the shared rule
    # admits enrolled students too.
    #
    # A MISSING subject answers 403, not 404, and with the identical body.
    # The gate needs the Subject instance, so the lookup cannot simply be
    # moved after it (the way courses.SubjectStudentsView orders its coarse
    # teacher-context check first). Returning a distinguishable 404 here
    # would leave the endpoint an existence oracle: an outsider could still
    # enumerate which subject ids are real by diffing 404 against 403, which
    # is a weaker version of the very leak this gate was added to close.
    # Callers only ever pass ids from their own course list, so they cannot
    # tell the difference.
    subject = Subject.objects.select_related("course").filter(pk=subject_id).first()
    if subject is None or not may_view_subject_directory(request, subject):
        return Response(
            {"detail": "You are not part of this course."},
            status=status.HTTP_403_FORBIDDEN,
        )

    enrollments = (
        Enrollment.objects.filter(
            course=subject.course,
            status=Enrollment.STATUS_ACTIVE,   # "ACTIVE"
        )
        .select_related("user", "learner_profile")
        .exclude(user=request.user)
    )

    # One row per ACCOUNT, labelled with the enrolled STUDENT(S).
    #
    # Why not one row per student, which is what the picker visually wants:
    # neither GroupSessionInvite nor SessionParticipant has a
    # learner_profile field — both are keyed on User — so an invite
    # physically cannot target one sibling. Emitting two selectable rows for
    # two children of one account would be a lie: picking either produces
    # the identical account-level invite, and the pickers' own
    # exclude-by-user_id would blank both rows on the first pick. Making
    # that real is a schema + room-identity change (LiveKit identity is the
    # User id), not a serializer change.
    #
    # What WAS broken and is fixed here: the row read `user.profile`, which
    # does not exist on this model at all — the related_name is
    # `learner_profiles` (plural). So `name` silently fell through to the
    # ACCOUNT's name and `student_id` was ALWAYS the empty string, for every
    # row, since this endpoint was written. A parent account showed the
    # parent's name with no student id, which is exactly why two enrolled
    # siblings were indistinguishable. Rows now carry the enrolled
    # children's names and real student ids, plus a `students` array so a
    # future per-profile invite has the data it needs without another
    # endpoint change.
    by_account = {}
    for enr in enrollments:
        entry = by_account.setdefault(enr.user_id, {"user": enr.user, "profiles": []})
        if enr.learner_profile is not None:
            entry["profiles"].append(enr.learner_profile)

    data = []
    for entry in by_account.values():
        user = entry["user"]
        profiles = entry["profiles"]

        students = [
            {
                "profile_id": str(p.id),
                "name": p.full_name or p.display_name or "Learner",
                "student_id": p.student_id or "",
            }
            for p in profiles
        ]

        # Legacy scalar fields stay populated for existing consumers (the
        # two JS pickers and the Flutter sheet all read name/student_id).
        # Several siblings on one account collapse into one label because
        # one invite is all the backend can express.
        if students:
            name = " / ".join(s["name"] for s in students)
            student_id = next((s["student_id"] for s in students if s["student_id"]), "")
        else:
            # Legacy enrollment with no learner_profile attached.
            name = user.get_full_name() or user.username
            student_id = ""

        if q:
            qlo = q.lower()
            haystack = f"{name} {student_id}".lower()
            if qlo not in haystack:
                continue

        data.append({
            "user_id": str(user.id),
            "name": name,
            "student_id": student_id,
            "students": students,
        })

    data.sort(key=lambda r: r["name"].lower())
    return Response(data)


