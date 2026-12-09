# PLACEMENT: skills/livekit_views.py  (replace the whole file)
# slot back to the expert's open grid (matches the existing decline behaviour).
"""
skills/livekit_views.py — LiveKit room token generation and session management.

Settings required (config/settings_base.py:402-404) — all three are read from
the environment with NO default, so an unset var leaves the attribute defined
as None rather than falling back:
    LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET

This docstring used to claim the settings carried "devkey"/"devsecret"
defaults. They never have. `_make_token` now checks explicitly and raises
ImproperlyConfigured instead of letting a None key surface as an opaque
ValueError from inside the JWT encoder.

Routes (wired in skills/urls.py):
    POST /skill/sessions/<id>/join/      → get LiveKit token
    GET  /skill/my-sessions/             → student's active sessions
    GET  /skill/teacher/sessions/        → teacher's session queue
    POST /skill/teacher/sessions/<id>/confirm/   → teacher confirms
    POST /skill/teacher/sessions/<id>/complete/  → teacher marks complete
"""
import json
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from . import cancellation as policy
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework import status as drf_status
from rest_framework.throttling import SimpleRateThrottle

from accounts.auth_flow import get_active_profile
from .models import SkillSession, ExpertProfile
from .notifications import push_skill_bell


# A skill session is a 1-on-1 tutorial booked in `duration_mins` (default 60).
# Two hours covers the longest booking plus overrun and reconnects, without
# leaving an unrevocable credential valid for most of a working day the way
# LiveKit's 6h default did.
SKILL_TOKEN_TTL = timedelta(hours=2)

# How early a confirmed session may be entered, and how long after its booked
# end it stays enterable. Mirrors livestream's T−15min join gate
# (livestream/views.py:367) and `lapse_unheld_sessions`'s own LAPSE_GRACE of
# 2h (skills/tasks.py:43), so a session the sweep is about to mark LAPSED is
# not still handing out tokens in the meantime.
from .session_display import SKILL_JOIN_GRACE, SKILL_JOIN_LEAD, joinable, session_topic  # noqa: E402


class SkillJoinThrottle(SimpleRateThrottle):
    """Per-ACCOUNT cap on skill-session token minting.

    Keyed on the user, never the IP. The rationale is spelled out in
    settings_base.py's own throttle comments: schools and families share one
    NAT address, so an IP-keyed cap on a join endpoint locks out a whole
    classroom at once. livestream's join uses `@ratelimit(key="user")` for
    exactly this reason, and 30/min matches the rate it settled on after a
    tighter cap stranded students on flaky mobile data mid-class.

    Falls back to the IP only for unauthenticated callers, which this view
    rejects anyway (IsAuthenticated) — it is there so the class cannot
    silently become a no-op if the permission class is ever relaxed.
    """

    scope = "skill_session_join"
    rate = "30/min"

    def get_cache_key(self, request, view):
        ident = (
            request.user.pk
            if request.user and request.user.is_authenticated
            else self.get_ident(request)
        )
        return self.cache_format % {"scope": self.scope, "ident": ident}


def _make_token(
    identity: str,
    room_name: str,
    *,
    can_publish: bool = True,
    metadata: dict | None = None,
    ttl: timedelta = SKILL_TOKEN_TTL,
) -> str:
    """
    Generate a LiveKit access token for a 1-on-1 skill session.

    AccessToken / VideoGrants live in `livekit.api` (the livekit-api package),
    NOT the top-level `livekit` rtc package. Importing them from `livekit`
    directly raises ImportError even when installed.

    This used to swallow that ImportError and return
    "livekit-stub::room=…::identity=…" so the endpoint "kept working in dev".
    It does not keep working — a stub is not a credential, so the room never
    connects; all the fallback bought was a 200 that looked like success while
    the join silently failed. A missing dependency is a deployment fault and
    must surface as one. Nothing consumes the stub string (grepped across all
    four frontends and the backend) so removing it breaks no caller.

    Likewise the old `getattr(settings, "LIVEKIT_API_KEY", "devkey")` defaults:
    settings_base always DEFINES these names (as None when the env var is
    unset), so the "devkey"/"devsecret" fallbacks were already unreachable —
    but they encoded the intent of signing tokens with a publicly-known secret
    rather than failing. Signing with None raises deep inside the JWT encoder
    with an opaque error; checking here names the actual problem.
    """
    from livekit.api import AccessToken, VideoGrants

    if not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET:
        raise ImproperlyConfigured(
            "LIVEKIT_API_KEY / LIVEKIT_API_SECRET are not set; refusing to "
            "mint a skill-session token."
        )

    token = AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
    token.with_identity(identity)
    if metadata:
        token.with_metadata(json.dumps(metadata, default=str))
    # Bounded TTL. LiveKit's own default is 6 hours, and a LiveKit token is an
    # unrevocable bearer credential — a 6h one for a 60-minute tutorial stays
    # valid long after the session is over. Every other feature in this
    # codebase already bounds it (livestream 2h, private sessions 60min,
    # instant guests 1min); this was the one that did not.
    token.with_ttl(ttl)
    token.with_grants(VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=can_publish,
        can_subscribe=True,
    ))
    return token.to_jwt()


class JoinSessionView(APIView):
    """
    POST /skill/sessions/<id>/join/
    Returns a LiveKit token + the WS URL for the session room.
    Both the learner and the expert can call this; the server decides
    whether the caller can publish based on which side they are.
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [SkillJoinThrottle]

    def post(self, request, session_id):
        user = request.user

        sess = SkillSession.objects.filter(id=session_id).select_related(
            "expert__teacher_profile__user", "learner_profile__account"
        ).first()
        if not sess:
            raise NotFound("Session not found.")

        # A session is only joinable once the expert has ACCEPTED it
        # (status 'confirmed'). A still-'requested' booking is pending and must
        # not be enterable by either side until the expert accepts.
        if sess.status != SkillSession.STATUS_CONFIRMED:
            raise PermissionDenied(
                f"Session is not joinable yet (status: {sess.status}). "
                "It must be accepted by the expert first."
            )

        # Decide identity + publish rights.
        is_expert   = (sess.expert.teacher_profile.user_id == user.id)
        is_learner  = (sess.learner_profile.account_id == user.id)

        if not is_expert and not is_learner:
            raise PermissionDenied("You are not a participant in this session.")

        # TIME WINDOW. `status == CONFIRMED` was previously the ONLY gate, so a
        # session booked three weeks out was enterable today, and one whose
        # slot had passed stayed enterable until a Celery sweep happened to
        # run. Both directions minted a real publish-capable token.
        #
        # Enforced at read time on purpose, not left to `lapse_unheld_sessions`
        # (skills/tasks.py:48). That sweep runs every 30 minutes and only ever
        # closes sessions in the past; if beat is down it never runs at all.
        # livestream makes the same choice for the same reason — its join
        # flips a lapsed session to COMPLETED inline (views.py:259-263) rather
        # than trusting a timer. A session with no `scheduled_for` is left
        # alone: the lapse task deliberately treats that as a data problem to
        # surface rather than bury, and this must not diverge from it.
        now = timezone.now()
        if sess.scheduled_for:
            if now < sess.scheduled_for - SKILL_JOIN_LEAD:
                raise PermissionDenied(
                    "This session has not started yet. You can join from 15 "
                    "minutes before the scheduled time."
                )
            ends_at = sess.scheduled_for + timedelta(minutes=sess.duration_mins or 0)
            if now > ends_at + SKILL_JOIN_GRACE:
                raise PermissionDenied("This session's time has passed.")

        room_name   = f"skill-session-{sess.id.hex}"
        identity    = f"expert-{user.id}" if is_expert else f"learner-{user.id}"
        can_publish = True   # both sides can publish their camera/mic

        # Role metadata, matching what the other three LiveKit features ship.
        # Informational only — every privileged action is re-checked
        # server-side, because in-room metadata is trivially spoofed by a
        # modified client and must never be an authorization input.
        token = _make_token(
            identity,
            room_name,
            can_publish=can_publish,
            metadata={
                "role": "expert" if is_expert else "learner",
                "type": "skill_session",
                "session_id": str(sess.id),
                "user_id": str(user.id),
            },
        )

        # The expert entering the room IS "starting the class". Stamp it once so
        # the learner's dashboard can show a live "Join now" prompt immediately,
        # regardless of the originally scheduled time.
        if is_expert and sess.started_at is None:
            sess.started_at = timezone.now()
            sess.save(update_fields=["started_at", "updated_at"])

        # settings defines LIVEKIT_URL (not LIVEKIT_WS_URL); fall back to the
        # old name then localhost so existing envs keep working.
        ws_url = (
            getattr(settings, "LIVEKIT_URL", None)
            or getattr(settings, "LIVEKIT_WS_URL", None)
            or "ws://localhost:7880"
        )

        return Response({
            "token":     token,
            "ws_url":    ws_url,
            "room":      room_name,
            "identity":  identity,
            "is_expert": is_expert,
        })


class MySessionsView(APIView):
    """GET /skill/my-sessions/ — learner's sessions."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        learner = get_active_profile(request)
        if not learner:
            raise PermissionDenied("Select a learner profile.")
        qs = SkillSession.objects.filter(
            learner_profile=learner
        ).select_related("expert").order_by("-created_at")
        return Response([_session_card(s) for s in qs])


class TeacherSessionsView(APIView):
    """GET /skill/teacher/sessions/ — expert's incoming sessions."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        ep = ExpertProfile.objects.filter(
            teacher_profile__user=request.user, is_listed=True
        ).first()
        if not ep:
            raise PermissionDenied("No listed expert profile.")
        st = request.query_params.get("status")
        qs = ep.sessions.select_related("learner_profile").order_by("-created_at")
        if st:
            qs = qs.filter(status=st)
        return Response([_session_card(s, teacher_view=True) for s in qs])


class TeacherConfirmSessionView(APIView):
    """POST /skill/teacher/sessions/<id>/confirm/"""
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        sess = _teacher_session(request.user, session_id)
        if sess.status != SkillSession.STATUS_REQUESTED:
            raise ValidationError("Session is not in 'requested' state.")
        sess.status = SkillSession.STATUS_CONFIRMED
        # Set scheduled time if provided.
        scheduled_for = request.data.get("scheduled_for")
        if scheduled_for:
            sess.scheduled_for = scheduled_for
        sess.save(update_fields=["status","scheduled_for","updated_at"])
        push_skill_bell(sess, "confirmed", actor=request.user)
        return Response({"detail": "Session confirmed.", "id": str(sess.id)})


class TeacherCompleteSessionView(APIView):
    """POST /skill/teacher/sessions/<id>/complete/"""
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        sess = _teacher_session(request.user, session_id)
        if sess.status != SkillSession.STATUS_CONFIRMED:
            raise ValidationError("Session must be confirmed before completing.")
        sess.status = SkillSession.STATUS_COMPLETED
        sess.save(update_fields=["status","updated_at"])
        # Bump expert session counter.
        ep = sess.expert
        ep.sessions_count = SkillSession.objects.filter(
            expert=ep, status=SkillSession.STATUS_COMPLETED
        ).count()
        ep.save(update_fields=["sessions_count"])
        # Release the reserved weekly slot back to the expert's open grid so the
        # same recurring time can be booked again. (Decline does the same.)
        if sess.slot_key:
            from .teacher_views import free_slot
            free_slot(ep, sess.slot_key)
        push_skill_bell(sess, "completed", actor=request.user)
        return Response({"detail": "Session marked complete."})


class TeacherMarkPaidView(APIView):
    """
    POST /skill/teacher/sessions/<id>/mark-paid/

    Booking is direct P2P (see CreateOrderView's docstring) — the platform
    never collects or observes the transfer. This lets the expert, who IS
    the party that actually receives the money, record that they got it, so
    both sides have a persistent, shared record instead of only the one-time
    booking-confirmation toast. Purely informational: never a gate on
    joining/completing/reviewing a session. Idempotent — marking an
    already-paid session paid again is a no-op, not an error.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        sess = _teacher_session(request.user, session_id)
        if sess.payment_status != SkillSession.PAYMENT_PAID:
            sess.payment_status = SkillSession.PAYMENT_PAID
            sess.paid_at = timezone.now()
            sess.save(update_fields=["payment_status", "paid_at", "updated_at"])
            push_skill_bell(sess, "paid", actor=request.user)
        return Response({
            "detail": "Session marked paid.",
            "payment_status": sess.payment_status,
            "paid_at": sess.paid_at,
        })


class TeacherSessionNoteView(APIView):
    """PUT /skill/teacher/sessions/<id>/note/  body: { note: str }

    Teacher-private note about a session (Bookings › Past "+Note"/"●Notes"),
    never visible to the student.
    """
    permission_classes = [IsAuthenticated]

    def put(self, request, session_id):
        sess = _teacher_session(request.user, session_id)
        sess.teacher_note = (request.data.get("note") or "").strip()
        sess.save(update_fields=["teacher_note", "updated_at"])
        return Response({"note": sess.teacher_note})


class TeacherReportNoShowView(APIView):
    """POST /skill/teacher/sessions/<id>/report-no-show/

    Only valid once the session's scheduled window has passed on a
    CONFIRMED session. Per WORKFLOW.md §4 the session is forfeited — the
    teacher is paid in full — so this flags no_show and forces COMPLETED
    rather than leaving the session hanging in CONFIRMED forever.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        from .teacher_views import free_slot

        sess = _teacher_session(request.user, session_id)
        if sess.no_show:
            # Idempotent — a second report must not move the mark's date and
            # stretch the learner's booking pause.
            return Response({"detail": "No-show reported.", "no_show": True})
        if sess.status not in (SkillSession.STATUS_CONFIRMED, SkillSession.STATUS_COMPLETED):
            raise ValidationError("Only a confirmed or completed session can be reported no-show.")
        now = timezone.now()
        if sess.scheduled_for and now < sess.scheduled_for:
            raise ValidationError("Can't report a no-show before the session's scheduled time.")
        sess.no_show = True
        sess.no_show_reported_at = now
        # Cancellation policy: a learner no-show is a mark against the
        # learner (3 in 30 days pauses their bookings).
        penalty_fields = policy.record_penalty(
            sess, SkillSession.PENALTY_LEARNER, SkillSession.PENALTY_NO_SHOW, now)
        sess.status = SkillSession.STATUS_COMPLETED
        sess.save(update_fields=["no_show", "no_show_reported_at", "status", "updated_at",
                                 *penalty_fields])

        ep = sess.expert
        ep.sessions_count = SkillSession.objects.filter(
            expert=ep, status=SkillSession.STATUS_COMPLETED
        ).count()
        ep.save(update_fields=["sessions_count"])
        if sess.slot_key:
            free_slot(ep, sess.slot_key)
        return Response({"detail": "No-show reported.", "no_show": True})


# ── helpers ──────────────────────────────────────────────────────────────────

def _teacher_session(user, session_id):
    ep = ExpertProfile.objects.filter(teacher_profile__user=user).first()
    if not ep:
        raise PermissionDenied("No expert profile.")
    sess = SkillSession.objects.filter(id=session_id, expert=ep).first()
    if not sess:
        raise NotFound("Session not found.")
    return sess


def _session_card(s, teacher_view=False):
    from django.utils import timezone
    if teacher_view:
        who_name = s.learner_profile.display_name or s.learner_profile.full_name or "Student"
        who_id   = str(s.learner_profile.id)
    else:
        who_name = s.expert.display_name()
        who_id   = str(s.expert.id)
    # A confirmed session is joinable. It is "live" once the expert has started
    # it (started_at set) — and still considered live until it's completed.
    is_confirmed = s.status == SkillSession.STATUS_CONFIRMED
    is_live = bool(is_confirmed and s.started_at)
    return {
        "id":            str(s.id),
        "status":        s.status,
        "contact_mode":  s.contact_mode,
        "scheduled_for": s.scheduled_for,
        "started_at":    s.started_at,
        "live":          is_live,
        "joinable":      joinable(s),
        "duration_mins": s.duration_mins,
        "no_show":       s.no_show,
        # Reschedule handshake (WORKFLOW.md §3) — needed so the awaiting-
        # student UI can render the teacher's proposed slot/reason.
        "proposed_scheduled_for": s.proposed_scheduled_for,
        "reschedule_reason":      s.reschedule_reason,
        "note":          s.note,
        "topic":         session_topic(s.note),
        "teacher_note":  s.teacher_note if teacher_view else None,  # private, never to the student
        "meeting_url":   s.meeting_url,
        "payment_status":s.payment_status,
        "paid_at":       s.paid_at,
        "amount":        s.amount,
        "created_at":    s.created_at,
        ("learner" if teacher_view else "expert"): {"id": who_id, "name": who_name},
        # Cancellation policy (skills/cancellation.py).
        **(policy.teacher_view(s) if teacher_view else policy.learner_view(s)),
    }


# ── Admin: platform-wide session monitor ─────────────────────────────────
from accounts.permissions import IsAdmin


class AdminSessionListView(APIView):
    """
    GET /skill/admin/sessions/?status=<status>  → all 1-on-1 sessions.

    A friendly, read-only replacement for the raw Django-admin SkillSession
    list: every booking across the platform with learner, expert, status, and
    schedule. Optional ?status= filter (requested/confirmed/completed/cancelled).
    """
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request):
        qs = (SkillSession.objects
              .select_related("learner_profile", "expert", "expert__teacher_profile")
              .order_by("-created_at"))
        st = request.query_params.get("status")
        if st:
            qs = qs.filter(status=st)
        qs = qs[:300]  # cap for safety

        from .attendance_models import SkillSessionAttendance

        def _display_name(user):
            lp = user.self_learner_profile()
            if lp:
                return lp.display_name or lp.full_name or user.email
            return user.email

        attendance_by_session = {}
        for a in (SkillSessionAttendance.objects
                  .filter(session__in=qs)
                  .select_related("user")):
            attendance_by_session.setdefault(a.session_id, []).append({
                "user_id": str(a.user_id),
                "name": _display_name(a.user),
                "joined_at": a.joined_at,
                "left_at": a.left_at,
                "total_seconds": a.total_seconds,
            })

        rows = []
        for s in qs:
            learner = (s.learner_profile.display_name
                       or s.learner_profile.full_name or "Student")
            rows.append({
                "id":            str(s.id),
                "learner":       learner,
                "expert":        s.expert.display_name(),
                "expert_id":     str(s.expert.id),
                "status":        s.status,
                "scheduled_for": s.scheduled_for,
                "started_at":    s.started_at,
                "duration_mins": s.duration_mins,
                "created_at":    s.created_at,
                # Real attendance (LiveKit webhook), where duration_mins above
                # is only the SCHEDULED length, not actual watch time.
                "attendance":    attendance_by_session.get(s.id, []),
            })

        # Small status summary so the admin page can show counts.
        from django.db.models import Count
        counts = {row["status"]: row["n"] for row in
                  SkillSession.objects.values("status").annotate(n=Count("id"))}
        return Response({"sessions": rows, "counts": counts})


class AdminUserSkillProfileView(APIView):
    """
    GET /skill/admin/users/<user_id>/skill-profile/

    Skill-dev context for a single user, shown on the admin user-detail page:
      - whether they are an approved expert (+ a small summary), and
      - their 1-on-1 sessions as a LEARNER.
    Kept separate from the accounts user serializer so the skills app stays
    decoupled from accounts.
    """
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request, user_id):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        user = User.objects.filter(id=user_id).first()
        if not user:
            raise NotFound("User not found.")

        ep = ExpertProfile.objects.filter(teacher_profile__user=user).first()
        expert = None
        if ep:
            expert = {
                "id":         str(ep.id),
                "name":       ep.display_name(),
                "listed":     ep.is_listed,
                "advertised": ep.is_advertised(),
                "featured":   ep.is_featured,
                "rating":     float(ep.rating) if ep.rating is not None else None,
                "sessions":   ep.sessions_count,
                "reach":      ep.reach_count,
            }

        # `learner_profile__account`, not `__user`. LearnerProfile's FK to the
        # account is named `account` (accounts/models.py), and `user` is not a
        # field on it — the old lookup raised FieldError("Unsupported lookup
        # 'user'") on every call, so this admin endpoint was a guaranteed 500.
        # No test covered it; `JoinSessionView` two screens away gets it right
        # (`sess.learner_profile.account_id`).
        sessions = (SkillSession.objects
                    .filter(learner_profile__account=user)
                    .select_related("expert")
                    .order_by("-created_at")[:50])
        learner_sessions = [{
            "id":            str(s.id),
            "expert":        s.expert.display_name(),
            "status":        s.status,
            "scheduled_for": s.scheduled_for,
            "created_at":    s.created_at,
        } for s in sessions]

        return Response({
            "is_expert":        bool(ep),
            "expert":           expert,
            "learner_sessions": learner_sessions,
        })
