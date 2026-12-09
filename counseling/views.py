# PLACEMENT: backend/backend/counseling/views.py   (NEW FILE)
# DEPLOY:    /app/shiksha-backend/counseling/views.py
#
# API surface, by audience:
#
# PUBLIC (landing site)
#   GET  /counseling/specializations/
#   GET  /counseling/counselors/?specialization=&language=&search=
#   GET  /counseling/counselors/<id>/
#   GET  /counseling/counselors/<id>/slots/?days=14
#
# STUDENT (any authenticated account; learner_profile_id lets a parent act
# for a dependent — ownership is always checked against request.user)
#   GET/PUT /counseling/intake/?learner_profile_id=
#   GET  /counseling/match/?learner_profile_id=
#   POST /counseling/appointments/create/
#   GET  /counseling/appointments/?status=&upcoming=1
#   POST /counseling/appointments/<id>/cancel/
#   GET/PUT  /counseling/appointments/<id>/assessment/
#   POST /counseling/appointments/<id>/assessment/submit/
#   GET  /counseling/reports/
#
# COUNSELOR (approved CounselorProfile on the account)
#   POST /counseling/counselor/apply/          (any authenticated user)
#   GET/PUT /counseling/counselor/me/
#   GET/POST /counseling/counselor/availability/
#   DELETE   /counseling/counselor/availability/<id>/
#   GET  /counseling/counselor/appointments/?status=&upcoming=1
#   POST /counseling/counselor/appointments/<id>/meeting-link/
#   POST /counseling/counselor/appointments/<id>/complete/
#   GET  /counseling/counselor/appointments/<id>/student/
#   GET/POST /counseling/counselor/appointments/<id>/notes/
#   GET/PUT  /counseling/counselor/appointments/<id>/report/   (?publish)
#
# ADMIN (is_staff — mirrors the teacher-approvals pattern)
#   GET  /counseling/admin/applications/?status=
#   POST /counseling/admin/applications/<id>/action/   approve · reject ·
#                                                      suspend · relist · reopen
#        400s when the action doesn't apply to the row's current status —
#        see AdminApplicationActionView.LEGAL_FROM for the transition table.
#   GET  /counseling/admin/appointments/?status=&search=&counselor=&page=&page_size=
#   GET  /counseling/admin/appointments/<id>/            (+ published report)
#   POST /counseling/admin/appointments/<id>/cancel/     {reason}
#   POST /counseling/admin/appointments/<id>/reassign/   {counselor_id, reason?}
#   POST /counseling/admin/leads/<contact_id>/assign/    {counselor_id, note?}
#   (counsellor) GET /counseling/counselor/leads/
#
# Every event notifies through the site-wide notifications app
# (verbs "counseling.*"); bookings and published reports also email.

from datetime import datetime, time, timedelta

from django.db import transaction
from django.db.models import Avg, Count, IntegerField, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import status
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdmin
from notifications.services import notify

from . import services
from .models import (
    Appointment, AssessmentResponse, AssessmentTemplate, AvailabilitySlot,
    CounselingIntake, CounselorProfile, CounselorTimeOff, SessionNote,
    SessionReport, SessionReview, Specialization,
)
from .serializers import (
    AdminAppointmentSerializer, AdminCounselorApplicationSerializer,
    AppointmentSerializer, AssessmentSerializer, AvailabilitySlotSerializer,
    CounselorCardSerializer, CounselorDetailSerializer,
    CounselorSelfSerializer, CreateAppointmentSerializer, IntakeSerializer,
    MatchedCounselorSerializer, SessionNoteSerializer,
    SessionReportSerializer, SessionReviewSerializer,
    SpecializationSerializer,
)


# =====================================================
# Helpers & permissions
# =====================================================

class IsApprovedCounselor(BasePermission):
    """Authenticated + an APPROVED CounselorProfile on this account."""

    message = "This endpoint is for approved counselors."

    def has_permission(self, request, view):
        if not request.user.is_authenticated:
            return False
        profile = getattr(request.user, "counselor_profile", None)
        if profile is None or profile.status != CounselorProfile.STATUS_APPROVED:
            return False
        request.counselor_profile = profile
        return True


def _resolve_learner_profile(request, learner_profile_id=None):
    """The learner profile the request acts for. Precedence:
      1. an explicitly-requested profile (self OR dependent) — MUST belong to
         this account;
      2. the ACTIVE profile from the session token — counselling is
         profile-level, so a booking/intake/assessment belongs to whichever
         learner profile is currently in context (not always the default);
      3. the account default, as a fallback for non-learner contexts / no token.
    Returns None when nothing matches (never someone else's profile)."""
    from accounts.models import LearnerProfile
    from accounts.auth_flow import get_active_profile

    user = request.user
    owned = LearnerProfile.objects.filter(account=user, is_active=True)
    if learner_profile_id:
        return owned.filter(pk=learner_profile_id).first()
    active = get_active_profile(request)
    if active is not None:
        return active
    if hasattr(user, "default_learner_profile"):
        lp = user.default_learner_profile()
        if lp is not None:
            return lp
    return owned.filter(is_default=True).first() or owned.first()


def _account_learner_ids(user):
    from accounts.models import LearnerProfile
    return list(
        LearnerProfile.objects.filter(account=user).values_list("id", flat=True)
    )


def _default_template():
    return (
        AssessmentTemplate.objects.filter(is_default=True).first()
        or AssessmentTemplate.objects.first()
    )


def _grant_counselor_role(user, approved_by=None):
    """Attach the COUNSELOR role to the account (idempotent). Uses the
    same Role/UserRole tables the rest of the platform uses, so
    user.has_role('COUNSELOR') — and forum COUNSELOR badges — work.

    `approved_by` IS recorded. It used to be accepted and dropped, which
    left the role row claiming nobody granted it: `accounts/admin.py:124`
    puts `approved_by`/`approved_at` in `list_display` and
    `accounts/rbac_views.py:214` returns them per role row, so a counsellor
    showed a blank approver on both surfaces. Every other admin grant path
    stamps them — the teacher branch (`accounts/views.py:1704`), the manual
    RBAC grant (`rbac_views.py:229`) and `UserRole.approve()`
    (`accounts/models.py:466`) — counselling was the only one that didn't.
    (`CounselorProfile.reviewed_by`/`reviewed_at` also record the decision,
    so this was never a total loss of audit trail.)

    On a re-approval the ORIGINAL `approved_at` is kept, matching the
    teacher branch: this stamp answers "when did this account first become
    a counsellor", while `CounselorProfile.reviewed_at` carries the latest
    decision. Overwriting here would leave nothing recording the first."""
    from accounts.models import Role, UserRole

    role, _ = Role.objects.get_or_create(name="COUNSELOR")
    now = timezone.now()
    defaults = {"is_active": True, "approved_at": now,
                "approved_by": approved_by}
    ur, created = UserRole.objects.get_or_create(
        user=user, role=role, defaults=defaults
    )
    if not created and (not ur.is_active or ur.approved_at is None):
        ur.is_active = True
        ur.approved_at = ur.approved_at or now
        ur.approved_by = ur.approved_by or approved_by
        ur.save(update_fields=["is_active", "approved_at", "approved_by"])
    return ur


def _revoke_counselor_role(user):
    """Deactivate the COUNSELOR role (idempotent). Mirrors the reject branch
    of the teacher endpoint (accounts/views.py:1727). There is only one
    counselling track, so unlike teachers there is no "another track is still
    approved" case to check first.

    ⚠ This matters even though `IsApprovedCounselor` gates the console on
    `status` and not on the role: `forum/utils.py:39` reads
    has_role("COUNSELOR") to award a COUNSELOR badge, so a rejected
    applicant kept wearing one. Deactivates rather than deletes, so a later
    `_grant_counselor_role` reactivates the same row."""
    from accounts.models import UserRole

    return UserRole.objects.filter(
        user=user, role__name="COUNSELOR", is_active=True
    ).update(is_active=False)


def _appointment_label(appt):
    return timezone.localtime(appt.scheduled_at).strftime("%d %b %Y, %I:%M %p")


# =====================================================
# PUBLIC — directory
# =====================================================

class ListSpecializationsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        qs = Specialization.objects.filter(is_active=True)
        return Response(SpecializationSerializer(qs, many=True).data)


def _with_session_count(qs):
    """Annotate completed-appointment count per counselor.

    A Subquery (not a joined Count(filter=...)) because the directory
    queryset already joins `specializations` (M2M, with `.distinct()`) —
    stacking a second joined aggregate on top of that would fan out across
    both relations and inflate the count.
    """
    completed = (
        Appointment.objects.filter(
            counselor_id=OuterRef("pk"), status=Appointment.STATUS_COMPLETED
        )
        .values("counselor_id")
        .annotate(c=Count("id"))
        .values("c")
    )
    return qs.annotate(
        session_count=Coalesce(Subquery(completed, output_field=IntegerField()), 0)
    )


class CounselorDirectoryView(APIView):
    """Public counselor directory (approved + listed only)."""

    permission_classes = [AllowAny]

    def get(self, request):
        qs = CounselorProfile.objects.filter(
            status=CounselorProfile.STATUS_APPROVED, is_listed=True
        ).prefetch_related("specializations")
        qs = _with_session_count(qs)

        spec = request.query_params.get("specialization")
        if spec:
            qs = qs.filter(specializations__name__iexact=spec)

        language = request.query_params.get("language")
        if language:
            qs = qs.filter(languages__icontains=language)

        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(display_name__icontains=search)
                | Q(bio__icontains=search)
                | Q(qualifications__icontains=search)
                | Q(specializations__name__icontains=search)
            )

        qs = qs.distinct().order_by("-avg_rating", "created_at")
        serializer = CounselorCardSerializer(
            qs, many=True, context={"request": request}
        )
        return Response({"results": serializer.data, "count": qs.count()})


class CounselorDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, counselor_id):
        qs = _with_session_count(
            CounselorProfile.objects.prefetch_related("specializations", "availability")
        )
        profile = get_object_or_404(
            qs,
            pk=counselor_id,
            status=CounselorProfile.STATUS_APPROVED,
            is_listed=True,
        )
        return Response(
            CounselorDetailSerializer(profile, context={"request": request}).data
        )


class PublicStatsView(APIView):
    """Site-wide counselling stats for the landing page hero — approved,
    listed counselors only, same visibility rule as the directory."""

    permission_classes = [AllowAny]

    def get(self, request):
        qs = CounselorProfile.objects.filter(
            status=CounselorProfile.STATUS_APPROVED, is_listed=True
        )
        agg = qs.aggregate(avg_rating=Avg("avg_rating"), counselor_count=Count("id"))
        total_sessions = Appointment.objects.filter(
            status=Appointment.STATUS_COMPLETED, counselor__in=qs
        ).count()
        return Response({
            "counselor_count": agg["counselor_count"] or 0,
            "avg_rating": round(float(agg["avg_rating"] or 0), 1),
            "total_sessions": total_sessions,
        })


class CounselorSlotsView(APIView):
    """Concrete bookable datetimes for the next N days."""

    permission_classes = [AllowAny]

    def get(self, request, counselor_id):
        profile = get_object_or_404(
            CounselorProfile, pk=counselor_id,
            status=CounselorProfile.STATUS_APPROVED, is_listed=True,
        )
        try:
            days = min(max(1, int(request.query_params.get("days", 14))), 30)
        except (TypeError, ValueError):
            days = 14
        slots = services.bookable_slots(
            profile, days=days,
            min_lead=(services.REQUEST_MIN_LEAD
                      if _booking_needs_approval() else None),
        )
        return Response({
            "counselor_id": profile.id,
            "duration_minutes": profile.session_duration_minutes,
            "slots": [timezone.localtime(s).isoformat() for s in slots],
        })


# =====================================================
# STUDENT — intake, matching
# =====================================================

class IntakeView(APIView):
    """GET returns (creating if needed) the intake for the acting learner
    profile; PUT updates it. Marked complete once at least one career
    interest is chosen — the gate before recommendations, per the spec."""

    permission_classes = [IsAuthenticated]

    def _intake(self, request):
        lp = _resolve_learner_profile(
            request,
            request.query_params.get("learner_profile_id")
            or request.data.get("learner_profile_id"),
        )
        if lp is None:
            return None, Response(
                {"detail": "No learner profile on this account."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        intake, _ = CounselingIntake.objects.get_or_create(learner_profile=lp)
        return intake, None

    def get(self, request):
        intake, err = self._intake(request)
        if err:
            return err
        return Response(IntakeSerializer(intake).data)

    def put(self, request):
        intake, err = self._intake(request)
        if err:
            return err
        serializer = IntakeSerializer(intake, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        intake = serializer.save()

        ids = request.data.get("career_interest_ids")
        if ids is not None:
            intake.career_interests.set(
                Specialization.objects.filter(id__in=ids, is_active=True)
            )
        if intake.career_interests.exists() and intake.completed_at is None:
            intake.completed_at = timezone.now()
            intake.save(update_fields=["completed_at"])
        return Response(IntakeSerializer(intake).data)


class MatchView(APIView):
    """Rule-based counselor recommendations for the acting learner profile."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        lp = _resolve_learner_profile(
            request, request.query_params.get("learner_profile_id")
        )
        if lp is None:
            return Response(
                {"detail": "No learner profile on this account."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        intake = getattr(lp, "counseling_intake", None)
        ranked = services.match_counselors(lp)
        serializer = MatchedCounselorSerializer(
            ranked, many=True, context={"request": request}
        )
        return Response({
            "results": serializer.data,
            "intake_complete": bool(intake and intake.is_complete),
            "learner_profile_id": str(lp.id),
        })


# =====================================================
# STUDENT — appointments
# =====================================================

class CreateAppointmentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = CreateAppointmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        counselor = get_object_or_404(
            CounselorProfile, pk=data["counselor_id"],
            status=CounselorProfile.STATUS_APPROVED, is_listed=True,
        )
        lp = _resolve_learner_profile(request, data.get("learner_profile_id"))
        if lp is None:
            return Response(
                {"detail": "No learner profile on this account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        when = data["scheduled_at"]
        duration = counselor.session_duration_minutes or 45
        needs_approval = _booking_needs_approval()
        if needs_approval and when < timezone.now() + services.REQUEST_MIN_LEAD:
            # The slots endpoint already hides these; this catches a stale
            # picker. A request this close to the start could only expire.
            return Response(
                {"detail": "Requests need at least 2 hours' notice so your "
                           "counsellor can reply — pick a later time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Lock the counselor row for the whole check-then-book critical
        # section — without this, two concurrent requests for the same
        # slot both pass booking_conflict() (neither has committed yet)
        # and both create a CONFIRMED appointment. Same pattern as the
        # already-fixed skill-booking races (skills/views.py's
        # ExpertProfile lock).
        with transaction.atomic():
            counselor = CounselorProfile.objects.select_for_update().get(pk=counselor.pk)

            if not services.inside_availability(counselor, when, duration):
                return Response(
                    {"detail": "That time is outside the counselor's availability."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if services.booking_conflict(counselor, when, duration):
                return Response(
                    {"detail": "That slot was just booked — pick another time."},
                    status=status.HTTP_409_CONFLICT,
                )

            # Default stays CONFIRMED — instant confirmation, exactly as
            # before. Only an admin turning on
            # GlobalSettings.counselling_booking_requires_approval makes a
            # booking wait for the counsellor (workflow §8 / §11 Requests).
            appt = Appointment.objects.create(
                learner_profile=lp,
                booked_by=request.user,
                counselor=counselor,
                scheduled_at=when,
                duration_minutes=duration,
                student_note=data.get("student_note", ""),
                status=(Appointment.STATUS_PENDING
                        if needs_approval
                        else Appointment.STATUS_CONFIRMED),
            )

        # Start the assessment right away (draft) so the dashboard can show
        # "complete your assessment before the session" per the spec.
        template = _default_template()
        if template is not None:
            AssessmentResponse.objects.create(
                appointment=appt, learner_profile=lp, template=template
            )

        label = _appointment_label(appt)
        sms_when = timezone.localtime(appt.scheduled_at).strftime("%I:%M %p, %d %b")
        pending = appt.status == Appointment.STATUS_PENDING
        # A PENDING booking is a request, not a booking: it must not be
        # announced as "confirmed", and must not fire the booking_confirmed
        # SMS template (counseling.booked's). counseling.requested carries
        # no SMS.
        notify(
            recipient=counselor.user,
            actor=request.user,
            verb="counseling.requested" if pending else "counseling.booked",
            title=(f"New request: {lp.display_name}" if pending
                   else f"New session booked: {lp.display_name}"),
            body=(f"{lp.display_name} asked for a session on {label}. "
                  "Approve or decline it in Requests." if pending
                  else f"{lp.display_name} booked a session on {label}."),
            link_url=(f"/counselor/requests" if pending
                      else f"/counselor/appointments/{appt.id}"),
            payload={"appointment_id": appt.id},
            audience_role="COUNSELOR",
            email=True,
            sms_vars={"title": f"with {lp.display_name}"[:30], "when": sms_when},
        )
        notify(
            recipient=request.user,
            verb="counseling.requested" if pending else "counseling.booked",
            title="Session requested" if pending else "Appointment confirmed",
            body=(f"You asked {counselor.display_name} for a session on {label}. "
                  "We'll tell you as soon as they reply." if pending
                  else f"Your session with {counselor.display_name} is on {label}."),
            link_url=f"/counseling/appointments/{appt.id}",
            payload={"appointment_id": appt.id},
            audience_role="STUDENT",
            email=True,
            sms_vars={"title": f"with {counselor.display_name}"[:30], "when": sms_when},
            learner_profile=lp,
        )

        return Response(
            AppointmentSerializer(appt, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class MyAppointmentsView(APIView):
    """Appointments visible to the profile in context — see
    _visible_appointments_q. A parent in their own profile still sees the
    sessions they booked for a child; a child sees only their own."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = Appointment.objects.filter(
            _visible_appointments_q(request)
        ).select_related("counselor", "learner_profile").prefetch_related(
            "counselor__specializations"
        )
        status_f = request.query_params.get("status")
        if status_f:
            qs = qs.filter(status=status_f)
        if request.query_params.get("upcoming") in ("1", "true"):
            qs = qs.filter(
                status=Appointment.STATUS_CONFIRMED,
                scheduled_at__gte=timezone.now(),
            ).order_by("scheduled_at")
        serializer = AppointmentSerializer(
            qs, many=True, context={"request": request}
        )
        return Response({"results": serializer.data, "count": qs.count()})


class CancelAppointmentView(APIView):
    """Either side cancels: the booking account or the counselor."""

    permission_classes = [IsAuthenticated]

    def post(self, request, appointment_id):
        appt = get_object_or_404(
            Appointment.objects.select_related("counselor", "learner_profile"),
            pk=appointment_id,
        )
        # Profile-scoped, not just account-scoped — a sibling must not be able
        # to cancel another child's counselling session.
        is_booker = _owns_appointment(request, appt)
        is_counselor = appt.counselor.user_id == request.user.id
        if not (is_booker or is_counselor):
            return Response(
                {"detail": "Not your appointment."},
                status=status.HTTP_403_FORBIDDEN,
            )
        was_pending = appt.status == Appointment.STATUS_PENDING
        if was_pending and not is_booker:
            # A counsellor answers a request with a reasoned decline, which
            # is what the student's card renders — not a cancellation.
            return Response(
                {"detail": "This is still a request — decline it instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if appt.status not in (Appointment.STATUS_PENDING,
                               Appointment.STATUS_CONFIRMED):
            return Response(
                {"detail": f"This appointment is already {appt.status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        appt.status = Appointment.STATUS_CANCELLED
        appt.cancel_reason = (request.data.get("reason") or "")[:300]
        appt.cancelled_by = request.user
        appt.save(update_fields=["status", "cancel_reason", "cancelled_by",
                                 "updated_at"])

        label = _appointment_label(appt)
        sms_when = timezone.localtime(appt.scheduled_at).strftime("%I:%M %p, %d %b")
        if is_counselor:
            notify(
                recipient=appt.booked_by,
                actor=request.user,
                verb="counseling.cancelled",
                title="Session cancelled by your counselor",
                body=f"Your session on {label} with {appt.counselor.display_name} was cancelled."
                     + (f' Reason: "{appt.cancel_reason}"' if appt.cancel_reason else ""),
                link_url="/counseling/appointments",
                payload={"appointment_id": appt.id},
                audience_role="STUDENT",
                email=True,
                sms_vars={"title": f"with {appt.counselor.display_name}"[:30],
                          "when": sms_when},
                learner_profile=appt.learner_profile,
            )
        else:
            notify(
                recipient=appt.counselor.user,
                actor=request.user,
                verb="counseling.cancelled",
                title=(f"Request withdrawn: {appt.learner_profile.display_name}"
                       if was_pending else
                       f"Session cancelled: {appt.learner_profile.display_name}"),
                body=(f"The request for {label} was withdrawn by the student."
                      if was_pending else
                      f"The session on {label} was cancelled by the student."),
                link_url="/counselor/appointments",
                payload={"appointment_id": appt.id},
                audience_role="COUNSELOR",
                sms_vars={"title": f"with {appt.learner_profile.display_name}"[:30],
                          "when": sms_when},
            )
        return Response({"detail": "Appointment cancelled.", "status": appt.status})


# =====================================================
# STUDENT — assessment & reports
# =====================================================

def _owns_appointment(request, appt):
    """May this REQUEST act on this appointment?

    Account ownership alone is not enough. On a one-email/many-children
    account, `appt.learner_profile.account_id == request.user.id` is true for
    EVERY sibling, so child A in learner context could read, overwrite and
    submit child B's career assessment, and cancel B's session — the most
    sensitive data in this app.

    When a learner profile is in context, the appointment must belong to THAT
    profile. With no learner profile in context (a parent managing from the
    account level, or a counsellor-side call), fall back to account ownership,
    which is the pre-existing behaviour and is correct there.

    Mirrors sessions_app/views.py's _get_owned_session, which fixed exactly
    this "a sibling could cancel another child's session" bug.
    """
    from accounts.auth_flow import get_active_profile

    if appt.booked_by_id != request.user.id and appt.learner_profile.account_id != request.user.id:
        return False
    active = get_active_profile(request)
    if active is not None and appt.learner_profile_id != active.id:
        # The one exception: the account holder, in their OWN profile,
        # manages the sessions they booked for a child. A sibling in a
        # dependent profile still cannot reach them.
        return (active.relationship == active.RELATIONSHIP_SELF
                and appt.booked_by_id == request.user.id)
    return True


def _visible_appointments_q(request, prefix=""):
    """Which appointments a student-side LIST may show. Same rule as
    _owns_appointment, as a query — a list must never show what its own
    detail/cancel endpoints would refuse.

      * no learner profile in context → every profile on the account
        (account-level parent view, the pre-existing behaviour);
      * a dependent profile in context → only that profile's sessions
        (siblings on one account used to see each other's sessions and
        published reports);
      * the account holder's own profile → their sessions plus any they
        booked for someone else.
    """
    from accounts.auth_flow import get_active_profile

    active = get_active_profile(request)
    if active is None:
        return Q(**{f"{prefix}learner_profile_id__in":
                    _account_learner_ids(request.user)})
    q = Q(**{f"{prefix}learner_profile_id": active.id})
    if active.relationship == active.RELATIONSHIP_SELF:
        q |= Q(**{f"{prefix}booked_by_id": request.user.id,
                  f"{prefix}learner_profile__account_id": request.user.id})
    return q


def _assessment_for_student(request, appointment_id):
    appt = get_object_or_404(
        Appointment.objects.select_related("learner_profile"), pk=appointment_id)
    if not _owns_appointment(request, appt):
        return None, Response({"detail": "Not your appointment."},
                              status=status.HTTP_403_FORBIDDEN)
    assessment = getattr(appt, "assessment", None)
    if assessment is None:
        template = _default_template()
        if template is None:
            return None, Response(
                {"detail": "No assessment template configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        assessment = AssessmentResponse.objects.create(
            appointment=appt, learner_profile=appt.learner_profile, template=template
        )
    return assessment, None


class AssessmentView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, appointment_id):
        assessment, err = _assessment_for_student(request, appointment_id)
        if err:
            return err
        return Response(AssessmentSerializer(assessment).data)

    def put(self, request, appointment_id):
        assessment, err = _assessment_for_student(request, appointment_id)
        if err:
            return err
        if assessment.status == AssessmentResponse.STATUS_SUBMITTED:
            return Response(
                {"detail": "Already submitted — it's with your counselor."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        answers = request.data.get("answers")
        if not isinstance(answers, dict):
            return Response({"detail": "answers must be an object."},
                            status=status.HTTP_400_BAD_REQUEST)
        assessment.answers = {**assessment.answers, **answers}
        assessment.save(update_fields=["answers", "updated_at"])
        return Response(AssessmentSerializer(assessment).data)


class SubmitAssessmentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, appointment_id):
        assessment, err = _assessment_for_student(request, appointment_id)
        if err:
            return err
        if assessment.status == AssessmentResponse.STATUS_SUBMITTED:
            return Response({"detail": "Already submitted."},
                            status=status.HTTP_400_BAD_REQUEST)
        assessment.status = AssessmentResponse.STATUS_SUBMITTED
        assessment.submitted_at = timezone.now()
        assessment.save(update_fields=["status", "submitted_at"])

        appt = assessment.appointment
        notify(
            recipient=appt.counselor.user,
            actor=request.user,
            verb="counseling.assessment",
            title=f"Assessment submitted: {appt.learner_profile.display_name}",
            body=f"The career assessment for the session on {_appointment_label(appt)} is ready to review.",
            link_url=f"/counselor/appointments/{appt.id}",
            payload={"appointment_id": appt.id},
            audience_role="COUNSELOR",
        )
        return Response({"detail": "Assessment submitted.", "status": assessment.status})


class MyReportsView(APIView):
    """Published reports for the appointments this profile may see."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = SessionReport.objects.filter(
            _visible_appointments_q(request, prefix="appointment__"),
            is_published=True,
        ).select_related("appointment__learner_profile", "counselor").order_by("-published_at")
        serializer = SessionReportSerializer(
            qs, many=True, context={"request": request}
        )
        return Response({"results": serializer.data, "count": qs.count()})


# =====================================================
# COUNSELOR — onboarding & profile
# =====================================================

class ApplyCounselorView(APIView):
    """Anyone signed in can apply. Creates a PENDING CounselorProfile that
    admins review — mirror of the teacher-approvals flow. Approval grants
    the COUNSELOR role."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if hasattr(request.user, "counselor_profile"):
            return Response(
                {"detail": "You already have a counselor profile.",
                 "status": request.user.counselor_profile.status},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = {k: v for k, v in request.data.items() if k != "user"}
        data.setdefault("display_name", request.user.username)
        serializer = CounselorSelfSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        profile = serializer.save(user=request.user)

        notify(
            recipient=request.user,
            verb="counseling.application",
            title="Counselor application received",
            body="Our team will review your profile and get back to you.",
            link_url="/counselor/apply",
            payload={"counselor_profile_id": profile.id},
        )
        return Response(
            CounselorSelfSerializer(profile).data, status=status.HTTP_201_CREATED
        )


class ReapplyCounselorView(APIView):
    """POST /api/counseling/counselor/reapply/ — put a REJECTED application
    back in front of the admins.

    Why this exists as its own endpoint rather than letting the profile PUT
    do it: `status` is read-only on CounselorSelfSerializer, deliberately, so
    nobody can approve themselves by PATCHing a field. That also meant a
    rejected applicant could edit their details forever and never re-enter
    the queue — while the console's rejected screen told them "you can update
    your profile details and our team can take another look". The promise was
    real; the route back was missing.

    The ONLY transition allowed here is rejected → pending. Pending is
    already in the queue, approved has nothing to re-apply for, and
    suspended is an admin action a user must not be able to undo — each is
    refused explicitly rather than silently ignored.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile = getattr(request.user, "counselor_profile", None)
        if profile is None:
            return Response({"detail": "No counselor profile."},
                            status=status.HTTP_404_NOT_FOUND)
        if profile.status != CounselorProfile.STATUS_REJECTED:
            return Response(
                {"detail": "Only a rejected application can be re-submitted.",
                 "status": profile.status},
                status=status.HTTP_400_BAD_REQUEST,
            )

        profile.status = CounselorProfile.STATUS_PENDING
        # The old note belongs to the decision just superseded; leaving it
        # would show the applicant last round's rejection reason while they
        # wait for this round's verdict.
        profile.review_note = ""
        profile.reviewed_by = None
        profile.reviewed_at = None
        profile.save(update_fields=[
            "status", "review_note", "reviewed_by", "reviewed_at",
        ])

        notify(
            recipient=request.user,
            verb="counseling.application",
            title="Counsellor application re-submitted",
            body="Our team will take another look and get back to you.",
            link_url="/counselor/apply",
            payload={"counselor_profile_id": profile.id},
        )
        return Response(CounselorSelfSerializer(profile).data)


class CounselorMeView(APIView):
    """The counselor's own profile — visible in any status so an applicant
    can watch/edit their pending application."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = getattr(request.user, "counselor_profile", None)
        if profile is None:
            return Response({"detail": "No counselor profile."},
                            status=status.HTTP_404_NOT_FOUND)
        return Response(CounselorSelfSerializer(profile).data)

    def put(self, request):
        profile = getattr(request.user, "counselor_profile", None)
        if profile is None:
            return Response({"detail": "No counselor profile."},
                            status=status.HTTP_404_NOT_FOUND)
        serializer = CounselorSelfSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        return Response(CounselorSelfSerializer(serializer.save()).data)


class AvailabilityView(APIView):
    permission_classes = [IsApprovedCounselor]

    def get(self, request):
        qs = request.counselor_profile.availability.all()
        return Response(AvailabilitySlotSerializer(qs, many=True).data)

    def post(self, request):
        serializer = AvailabilitySlotSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        slot = serializer.save(counselor=request.counselor_profile)
        return Response(AvailabilitySlotSerializer(slot).data,
                        status=status.HTTP_201_CREATED)


class AvailabilityDeleteView(APIView):
    permission_classes = [IsApprovedCounselor]

    def delete(self, request, slot_id):
        slot = get_object_or_404(
            AvailabilitySlot, pk=slot_id, counselor=request.counselor_profile
        )
        slot.delete()
        return Response({"detail": "Slot removed."},
                        status=status.HTTP_204_NO_CONTENT)


# =====================================================
# COUNSELOR — sessions
# =====================================================

class CounselorAppointmentsView(APIView):
    permission_classes = [IsApprovedCounselor]

    def get(self, request):
        qs = Appointment.objects.filter(
            counselor=request.counselor_profile
        ).select_related("learner_profile", "counselor")
        status_f = request.query_params.get("status")
        if status_f:
            qs = qs.filter(status=status_f)
        if request.query_params.get("upcoming") in ("1", "true"):
            qs = qs.filter(
                status=Appointment.STATUS_CONFIRMED,
                scheduled_at__gte=timezone.now(),
            ).order_by("scheduled_at")
        serializer = AppointmentSerializer(qs, many=True, context={"request": request})
        return Response({"results": serializer.data, "count": qs.count()})


def _own_appointment(request, appointment_id):
    return get_object_or_404(
        Appointment.objects.select_related("learner_profile", "counselor"),
        pk=appointment_id,
        counselor=request.counselor_profile,
    )


class SetMeetingLinkView(APIView):
    permission_classes = [IsApprovedCounselor]

    def post(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        if appt.status not in (Appointment.STATUS_PENDING,
                               Appointment.STATUS_CONFIRMED):
            return Response(
                {"detail": f"This session is {appt.status} — no link needed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        link = (request.data.get("meeting_link") or "").strip()
        appt.meeting_link = link
        appt.save(update_fields=["meeting_link", "updated_at"])
        if link:
            notify(
                recipient=appt.booked_by,
                actor=request.user,
                verb="counseling.meeting_link",
                title="Your session link is ready",
                body=f"{appt.counselor.display_name} added the meeting link for {_appointment_label(appt)}.",
                link_url=f"/counseling/appointments/{appt.id}",
                payload={"appointment_id": appt.id, "meeting_link": link},
                audience_role="STUDENT",
            )
        return Response({"detail": "Meeting link saved.", "meeting_link": link})


class CompleteAppointmentView(APIView):
    permission_classes = [IsApprovedCounselor]

    def post(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        if appt.status != Appointment.STATUS_CONFIRMED:
            return Response({"detail": f"Appointment is {appt.status}."},
                            status=status.HTTP_400_BAD_REQUEST)
        if timezone.now() < appt.scheduled_at:
            return Response(
                {"detail": "This session hasn't started yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        no_show = request.data.get("no_show") in (True, "1", "true")
        appt.status = (
            Appointment.STATUS_NO_SHOW if no_show else Appointment.STATUS_COMPLETED
        )
        appt.save(update_fields=["status", "updated_at"])
        label = _appointment_label(appt)
        if no_show:
            notify(
                recipient=appt.booked_by,
                actor=request.user,
                verb="counseling.no_show",
                title=f"Missed session with {appt.counselor.display_name}",
                body=f"Your session on {label} was marked as missed. "
                     "You can book another time whenever you're ready.",
                link_url="/counseling/history",
                payload={"appointment_id": appt.id},
                audience_role="STUDENT",
                learner_profile=appt.learner_profile,
            )
        else:
            notify(
                recipient=appt.booked_by,
                actor=request.user,
                verb="counseling.completed",
                title=f"How was your session with {appt.counselor.display_name}?",
                body="Your session is complete. Rate it to help other students "
                     "— your counsellor's report will follow.",
                link_url=f"/counseling/appointments/{appt.id}",
                payload={"appointment_id": appt.id, "action": "review"},
                audience_role="STUDENT",
                learner_profile=appt.learner_profile,
            )
        return Response({"detail": "Updated.", "status": appt.status})


class CounselorStudentView(APIView):
    """Everything the counselor needs before a session: learner context,
    intake, and the submitted assessment. Draft assessments stay private
    to the student until submitted."""

    permission_classes = [IsApprovedCounselor]

    def get(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        lp = appt.learner_profile

        intake = getattr(lp, "counseling_intake", None)
        assessment = getattr(appt, "assessment", None)
        submitted = (
            assessment is not None
            and assessment.status == AssessmentResponse.STATUS_SUBMITTED
        )

        return Response({
            "appointment": AppointmentSerializer(
                appt, context={"request": request}).data,
            "learner": {
                "id": str(lp.id),
                "display_name": lp.display_name,
                "current_class": getattr(lp, "current_class", ""),
                "stream": getattr(lp, "stream", ""),
                "board": getattr(lp, "board", ""),
                "gender": getattr(lp, "gender", ""),
                "school_name": getattr(lp, "school_name", ""),
            },
            "intake": IntakeSerializer(intake).data if intake else None,
            "assessment": (
                AssessmentSerializer(assessment).data if submitted else None
            ),
            "assessment_status": assessment.status if assessment else "missing",
        })


class SessionNotesView(APIView):
    """Counselor-private notes. Students can never read these."""

    permission_classes = [IsApprovedCounselor]

    def get(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        notes = appt.notes.filter(counselor=request.counselor_profile)
        return Response(SessionNoteSerializer(notes, many=True).data)

    def post(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        content = (request.data.get("content") or "").strip()
        if not content:
            return Response({"detail": "content is required."},
                            status=status.HTTP_400_BAD_REQUEST)
        note = SessionNote.objects.create(
            appointment=appt, counselor=request.counselor_profile, content=content
        )
        return Response(SessionNoteSerializer(note).data,
                        status=status.HTTP_201_CREATED)


class CounselorNotesIndexView(APIView):
    """Completed sessions with private note status for the acting counselor."""

    permission_classes = [IsApprovedCounselor]

    def get(self, request):
        profile = request.counselor_profile
        sessions = Appointment.objects.filter(
            counselor=profile, status=Appointment.STATUS_COMPLETED,
        ).select_related("learner_profile").prefetch_related(
            Prefetch("notes", queryset=SessionNote.objects.filter(
                counselor=profile).order_by("-created_at"), to_attr="private_notes")
        )
        return Response({"results": [{
            "appointment_id": session.id,
            "learner_name": session.learner_profile.display_name,
            "scheduled_at": session.scheduled_at,
            "student_note": session.student_note,
            "note_count": len(session.private_notes),
            "latest_note": (SessionNoteSerializer(session.private_notes[0]).data
                            if session.private_notes else None),
        } for session in sessions]})


class SessionReportView(APIView):
    """GET/PUT the report for one appointment. PUT with publish=true makes
    it visible to the student and notifies them (bell + email). Published
    reports stay editable but cannot be unpublished (the student already
    saw it — retract by editing, not by hiding)."""

    permission_classes = [IsApprovedCounselor]

    def get(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        report = getattr(appt, "report", None)
        if report is None:
            return Response({"detail": "No report yet."},
                            status=status.HTTP_404_NOT_FOUND)
        return Response(SessionReportSerializer(
            report, context={"request": request}).data)

    def put(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        # Drafting may start while the session is still upcoming (prep);
        # publishing only once it actually happened. A pending, declined,
        # cancelled or missed session never gets a report.
        if appt.status not in (Appointment.STATUS_CONFIRMED,
                               Appointment.STATUS_COMPLETED):
            return Response(
                {"detail": f"This session is {appt.status} — there is nothing to report on."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if (request.data.get("publish") in (True, "1", "true")
                and appt.status != Appointment.STATUS_COMPLETED):
            return Response(
                {"detail": "Mark the session completed before publishing its report."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        report, _ = SessionReport.objects.get_or_create(
            appointment=appt, defaults={"counselor": request.counselor_profile}
        )
        serializer = SessionReportSerializer(
            report, data=request.data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        report = serializer.save()

        publish = request.data.get("publish") in (True, "1", "true")
        if publish and not report.is_published:
            report.is_published = True
            report.published_at = timezone.now()
            report.save(update_fields=["is_published", "published_at"])
            notify(
                recipient=appt.booked_by,
                actor=request.user,
                verb="counseling.report",
                title=f"Your counseling report is ready",
                body=f"{appt.counselor.display_name} published the report for your session on {_appointment_label(appt)}.",
                link_url=f"/counseling/reports",
                payload={"appointment_id": appt.id, "report_id": report.id},
                audience_role="STUDENT",
                email=True,
            )
        return Response(SessionReportSerializer(
            report, context={"request": request}).data)


# =====================================================
# ADMIN — approvals & oversight
# =====================================================

class AdminApplicationsView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request):
        qs = CounselorProfile.objects.select_related("user").prefetch_related(
            "specializations"
        )
        status_f = request.query_params.get("status", "pending")
        if status_f in dict(CounselorProfile.STATUS_CHOICES):
            qs = qs.filter(status=status_f)
        stats = {
            "pending": CounselorProfile.objects.filter(
                status=CounselorProfile.STATUS_PENDING).count(),
            "approved": CounselorProfile.objects.filter(
                status=CounselorProfile.STATUS_APPROVED).count(),
            "rejected": CounselorProfile.objects.filter(
                status=CounselorProfile.STATUS_REJECTED).count(),
        }
        return Response({
            "results": AdminCounselorApplicationSerializer(qs, many=True).data,
            "count": qs.count(),
            "stats": stats,
        })


class AdminApplicationActionView(APIView):
    """approve · reject · suspend · relist · reopen. Approve grants the COUNSELOR
    role; suspend hides from the directory and blocks the counselor
    console (status gate) without deleting anything.

    ⚠ Every action re-checks the row's CURRENT status under
    `select_for_update()` before touching it, and refuses with a 400 when
    the transition isn't legal. Without that re-check two admins clicking
    Approve seconds apart BOTH got a 200 and the applicant was emailed
    twice, and approve-then-reject silently un-approved a live counsellor
    with no error at all. The guard is PER ACTION rather than a blanket
    "must be pending" — see LEGAL_FROM."""

    permission_classes = [IsAdmin]

    # Which statuses each action may act FROM. Decided per action, and these
    # match the buttons CounselorApprovals.jsx offers on each tab:
    #
    #   approve   pending              NOT from `rejected` (Phase 6): a
    #                                  declined application is `reopen`ed
    #                                  back into the Pending queue and
    #                                  reviewed again with its details on
    #                                  screen, never approved in one click
    #                                  from the Rejected tab. NOT from
    #                                  `approved` — that is the double-click
    #                                  that emails twice. NOT from
    #                                  `suspended`; `relist` is that.
    #   reopen    rejected             Back to pending for re-review. Grants
    #                                  nothing; the approve that follows does.
    #   reject    pending, suspended   The ordinary decline, plus the terminal
    #                                  step for someone already paused. NOT
    #                                  from `approved`: un-approving a live
    #                                  counsellor must go through `suspend`
    #                                  first, so taking them down is a
    #                                  deliberate two-step rather than one
    #                                  mis-click on the Approved tab.
    #   suspend   approved             The only state with something to hide.
    #   relist    suspended, approved  `approved` is in there on purpose and
    #                                  is the genuinely repeatable case: the
    #                                  Django admin can clear `is_listed`
    #                                  while leaving the status approved, and
    #                                  relist is what re-lists them.
    #
    # approve and reject are the only two that notify, and neither can now
    # run twice on a row without an intervening state change in between.
    LEGAL_FROM = {
        "approve": (CounselorProfile.STATUS_PENDING,),
        "reject": (CounselorProfile.STATUS_PENDING,
                   CounselorProfile.STATUS_SUSPENDED),
        "suspend": (CounselorProfile.STATUS_APPROVED,),
        "relist": (CounselorProfile.STATUS_SUSPENDED,
                   CounselorProfile.STATUS_APPROVED),
        "reopen": (CounselorProfile.STATUS_REJECTED,),
    }
    ACTIONS = tuple(LEGAL_FROM)

    # The refusals an admin actually hits, phrased as "what happened and what
    # to do instead" — whoever reads this string is usually someone who just
    # clicked a button a colleague had already clicked.
    REFUSALS = {
        ("approve", CounselorProfile.STATUS_APPROVED):
            "This counsellor is already approved.",
        ("approve", CounselorProfile.STATUS_REJECTED):
            "This application was rejected — reopen it for review first, "
            "then approve it from the Pending tab.",
        ("approve", CounselorProfile.STATUS_SUSPENDED):
            "This counsellor is suspended — use 'relist' to put them back "
            "in the directory.",
        ("reject", CounselorProfile.STATUS_REJECTED):
            "This application has already been rejected.",
        ("reject", CounselorProfile.STATUS_APPROVED):
            "This counsellor is already approved — suspend them first if you "
            "want to take them down.",
        ("suspend", CounselorProfile.STATUS_SUSPENDED):
            "This counsellor is already suspended.",
        ("suspend", CounselorProfile.STATUS_PENDING):
            "This application hasn't been approved yet — reject it instead.",
        ("suspend", CounselorProfile.STATUS_REJECTED):
            "This application was rejected, so there is nothing to suspend.",
        ("relist", CounselorProfile.STATUS_PENDING):
            "This application hasn't been approved yet — approve it instead.",
        ("relist", CounselorProfile.STATUS_REJECTED):
            "This application was rejected — reopen it for review first.",
    }

    def _refusal(self, action, current):
        known = self.REFUSALS.get((action, current))
        if known:
            return known
        allowed = " or ".join(self.LEGAL_FROM[action])
        return (f"Cannot '{action}' an application that is '{current}' — "
                f"that action applies to a {allowed} application.")

    def post(self, request, profile_id):
        action = request.data.get("action")
        note = (request.data.get("note") or "")[:300]
        if action not in self.ACTIONS:
            return Response({"detail": f"Unknown action '{action}'."},
                            status=status.HTTP_400_BAD_REQUEST)

        # The read-check-write runs locked inside one transaction so a second
        # request blocks until the first commits and then sees the new status.
        # The notification is sent AFTER the commit, deliberately: an email
        # cannot be un-sent, so it must never go out for a write that a later
        # rollback discards.
        with transaction.atomic():
            profile = (
                CounselorProfile.objects
                .select_for_update()
                .select_related("user")
                .filter(pk=profile_id)
                .first()
            )
            if profile is None:
                return Response({"detail": "Application not found."},
                                status=status.HTTP_404_NOT_FOUND)

            current = profile.status
            if current not in self.LEGAL_FROM[action]:
                return Response(
                    {"detail": self._refusal(action, current), "status": current},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if action == "approve":
                profile.status = CounselorProfile.STATUS_APPROVED
                profile.is_listed = True
                _grant_counselor_role(profile.user, approved_by=request.user)
            elif action == "reject":
                profile.status = CounselorProfile.STATUS_REJECTED
                # `is_listed` defaults to True, so a rejected row was left
                # claiming to be listed. Every directory query also filters
                # on status, so this was never a leak — but it made the admin
                # list read wrong.
                profile.is_listed = False
                _revoke_counselor_role(profile.user)
            elif action == "suspend":
                profile.status = CounselorProfile.STATUS_SUSPENDED
                profile.is_listed = False
                # A suspended counsellor can't open the console, so their
                # future sessions would otherwise sit "confirmed" with
                # nobody coming. Cancel them and tell each family.
                stranded = list(
                    Appointment.objects.select_for_update()
                    .select_related("learner_profile", "booked_by")
                    .filter(counselor=profile,
                            status__in=(Appointment.STATUS_PENDING,
                                        Appointment.STATUS_CONFIRMED),
                            scheduled_at__gte=timezone.now())
                )
                for appt in stranded:
                    appt.status = Appointment.STATUS_CANCELLED
                    appt.cancel_reason = ("Your counsellor is no longer available. "
                                          "Please book with another counsellor.")
                    appt.cancelled_by = None
                    appt.save(update_fields=["status", "cancel_reason",
                                             "cancelled_by", "updated_at"])
            elif action == "relist":
                profile.status = CounselorProfile.STATUS_APPROVED
                profile.is_listed = True
            elif action == "reopen":
                profile.status = CounselorProfile.STATUS_PENDING
                profile.is_listed = False

            profile.review_note = note
            profile.reviewed_by = request.user
            profile.reviewed_at = timezone.now()
            profile.save()

        if action == "approve":
            notify(
                recipient=profile.user,
                actor=request.user,
                verb="counseling.approved",
                title="You're approved as a counselor 🎉",
                body="Your counselor profile is live. Set your weekly availability to start receiving bookings.",
                link_url="/counselor/availability",
                audience_role="COUNSELOR",
                email=True,
            )
        elif action == "reject":
            notify(
                recipient=profile.user,
                actor=request.user,
                verb="counseling.rejected",
                title="Counselor application update",
                body="Your application wasn't approved this time."
                     + (f' Note: "{note}"' if note else ""),
                link_url="/counselor/apply",
                email=True,
            )

        elif action == "reopen":
            notify(
                recipient=profile.user,
                actor=request.user,
                verb="counseling.application",
                title="Your counsellor application is being reviewed again",
                body="Our team has reopened your application and will get back to you.",
                link_url="/counselor/apply",
                payload={"counselor_profile_id": profile.id},
            )

        if action == "suspend":
            for appt in stranded:
                notify(
                    recipient=appt.booked_by,
                    verb="counseling.cancelled",
                    title=f"Session with {profile.display_name} cancelled",
                    body=(f"Your session on {_appointment_label(appt)} can't go ahead — "
                          f"{appt.cancel_reason}"),
                    link_url="/counseling/appointments",
                    payload={"appointment_id": appt.id},
                    audience_role="STUDENT",
                    email=True,
                    sms_vars={"title": f"with {profile.display_name}"[:30],
                              "when": timezone.localtime(appt.scheduled_at)
                                      .strftime("%I:%M %p, %d %b")},
                    learner_profile=appt.learner_profile,
                )

        return Response({"detail": f"{action} done.", "status": profile.status,
                         "is_listed": profile.is_listed,
                         "cancelled_appointments": len(stranded) if action == "suspend" else 0})


class AdminAppointmentsView(APIView):
    """Every appointment in every status, paginated.

    `?page=` (1-based) and `?page_size=` (default 50, max 200). It used to
    return the first 200 rows and nothing else, so on a busy month the
    oldest sessions simply weren't reachable from the console.
    """

    permission_classes = [IsAdmin]

    PAGE_SIZE = 50
    MAX_PAGE_SIZE = 200

    def _int(self, raw, default, lo, hi):
        try:
            return min(max(lo, int(raw)), hi)
        except (TypeError, ValueError):
            return default

    def get(self, request):
        qs = Appointment.objects.select_related(
            "counselor", "learner_profile", "booked_by", "report"
        ).prefetch_related("counselor__specializations").order_by("-scheduled_at", "-id")
        status_f = request.query_params.get("status")
        if status_f:
            qs = qs.filter(status=status_f)
        counselor_f = request.query_params.get("counselor")
        if counselor_f and str(counselor_f).isdigit():
            qs = qs.filter(counselor_id=int(counselor_f))
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(counselor__display_name__icontains=search)
                | Q(learner_profile__display_name__icontains=search)
                | Q(booked_by__email__icontains=search)
            )
        now = timezone.now()
        stats = {
            "upcoming": Appointment.objects.filter(
                status=Appointment.STATUS_CONFIRMED, scheduled_at__gte=now).count(),
            "pending": Appointment.objects.filter(
                status=Appointment.STATUS_PENDING).count(),
            "completed": Appointment.objects.filter(
                status=Appointment.STATUS_COMPLETED).count(),
            "counselors": CounselorProfile.objects.filter(
                status=CounselorProfile.STATUS_APPROVED).count(),
        }
        total = qs.count()
        page_size = self._int(request.query_params.get("page_size"),
                              self.PAGE_SIZE, 1, self.MAX_PAGE_SIZE)
        num_pages = max(1, -(-total // page_size))
        page = self._int(request.query_params.get("page"), 1, 1, num_pages)
        lo = (page - 1) * page_size
        return Response({
            "results": AdminAppointmentSerializer(
                qs[lo:lo + page_size], many=True, context={"request": request}).data,
            "count": total,
            "page": page,
            "page_size": page_size,
            "num_pages": num_pages,
            "stats": stats,
        })


def _admin_appointment(appointment_id, lock=False):
    qs = Appointment.objects.select_related(
        "counselor__user", "learner_profile", "booked_by")
    if lock:
        qs = qs.select_for_update()
    return qs.filter(pk=appointment_id).first()


class AdminAppointmentDetailView(APIView):
    """One appointment for the admin, with its PUBLISHED report and review.

    Never the counsellor's private notes, and never a draft report — the
    admin sees what the family sees, no more.
    """

    permission_classes = [IsAdmin]

    def get(self, request, appointment_id):
        appt = _admin_appointment(appointment_id)
        if appt is None:
            return Response({"detail": "Appointment not found."},
                            status=status.HTTP_404_NOT_FOUND)
        data = AdminAppointmentSerializer(appt, context={"request": request}).data
        report = SessionReport.objects.filter(
            appointment=appt, is_published=True).select_related(
            "counselor", "appointment__learner_profile").first()
        data["report"] = (SessionReportSerializer(
            report, context={"request": request}).data if report else None)
        data["cancelled_by_email"] = (appt.cancelled_by.email
                                      if appt.cancelled_by_id else "")
        return Response(data)


class AdminCancelAppointmentView(APIView):
    """An admin cancels a pending or confirmed appointment, with a reason
    that BOTH sides are told."""

    permission_classes = [IsAdmin]

    def post(self, request, appointment_id):
        reason = (request.data.get("reason") or "").strip()[:300]
        if not reason:
            return Response(
                {"detail": "Give a reason — the student and counsellor are both told it."},
                status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            appt = _admin_appointment(appointment_id, lock=True)
            if appt is None:
                return Response({"detail": "Appointment not found."},
                                status=status.HTTP_404_NOT_FOUND)
            if appt.status not in services.HOLDING_STATUSES:
                return Response(
                    {"detail": f"This appointment is already {appt.get_status_display().lower()}.",
                     "status": appt.status},
                    status=status.HTTP_400_BAD_REQUEST)
            was_pending = appt.status == Appointment.STATUS_PENDING
            appt.status = Appointment.STATUS_CANCELLED
            appt.cancel_reason = reason
            appt.cancelled_by = request.user
            appt.save(update_fields=["status", "cancel_reason", "cancelled_by",
                                     "updated_at"])

        # After the commit: a notification can't be un-sent.
        label = _appointment_label(appt)
        sms_when = timezone.localtime(appt.scheduled_at).strftime("%I:%M %p, %d %b")
        what = "request" if was_pending else "session"
        notify(
            recipient=appt.booked_by,
            actor=request.user,
            verb="counseling.cancelled",
            title=f"Session with {appt.counselor.display_name} cancelled",
            body=(f"Your {what} on {label} was cancelled by the ShikshaCom team. "
                  f'Reason: "{reason}"'),
            link_url="/counseling/appointments",
            payload={"appointment_id": appt.id},
            audience_role="STUDENT",
            email=True,
            sms_vars={"title": f"with {appt.counselor.display_name}"[:30],
                      "when": sms_when},
            learner_profile=appt.learner_profile,
        )
        notify(
            recipient=appt.counselor.user,
            actor=request.user,
            verb="counseling.cancelled",
            title=f"Session cancelled: {appt.learner_profile.display_name}",
            body=(f"The {what} on {label} was cancelled by the ShikshaCom team. "
                  f'Reason: "{reason}"'),
            link_url="/counselor/appointments",
            payload={"appointment_id": appt.id},
            audience_role="COUNSELOR",
            sms_vars={"title": f"with {appt.learner_profile.display_name}"[:30],
                      "when": sms_when},
        )
        return Response({"detail": "Appointment cancelled.", "status": appt.status})


class AdminReassignAppointmentView(APIView):
    """Move an upcoming pending/confirmed appointment to another approved
    counsellor at the SAME time.

    The new counsellor must be free then under the same rules as a fresh
    booking (weekly hours, time off, no overlap) — an admin override that
    double-books someone is a second problem, not a fix. Status is kept: a
    request stays a request (now in the new counsellor's queue), a confirmed
    session stays confirmed. The old counsellor's meeting link is cleared;
    their private notes and message thread stay theirs (both are keyed to
    the counsellor, so the new one never sees them).
    """

    permission_classes = [IsAdmin]

    def post(self, request, appointment_id):
        target_id = request.data.get("counselor_id")
        try:
            target_id = int(target_id)
        except (TypeError, ValueError):
            return Response({"detail": "Pick the counsellor to move it to."},
                            status=status.HTTP_400_BAD_REQUEST)
        reason = (request.data.get("reason") or "").strip()[:300]

        with transaction.atomic():
            appt = _admin_appointment(appointment_id, lock=True)
            if appt is None:
                return Response({"detail": "Appointment not found."},
                                status=status.HTTP_404_NOT_FOUND)
            if appt.status not in services.HOLDING_STATUSES:
                return Response(
                    {"detail": "Only a pending or confirmed session can be reassigned."},
                    status=status.HTTP_400_BAD_REQUEST)
            if appt.scheduled_at <= timezone.now():
                return Response(
                    {"detail": "This session has already started — it can't be reassigned."},
                    status=status.HTTP_400_BAD_REQUEST)
            if target_id == appt.counselor_id:
                return Response(
                    {"detail": "That is already this session's counsellor."},
                    status=status.HTTP_400_BAD_REQUEST)
            # Same lock order as a booking: the counsellor row first.
            target = (CounselorProfile.objects.select_for_update()
                      .select_related("user").filter(pk=target_id).first())
            if target is None or target.status != CounselorProfile.STATUS_APPROVED:
                return Response(
                    {"detail": "Sessions can only move to an approved counsellor."},
                    status=status.HTTP_400_BAD_REQUEST)
            if not services.inside_availability(target, appt.scheduled_at,
                                                appt.duration_minutes):
                return Response(
                    {"detail": f"{target.display_name} isn't available at that time "
                               "(outside their hours, or a day off)."},
                    status=status.HTTP_400_BAD_REQUEST)
            if services.booking_conflict(target, appt.scheduled_at,
                                         appt.duration_minutes):
                return Response(
                    {"detail": f"{target.display_name} already has a session then."},
                    status=status.HTTP_409_CONFLICT)
            previous = appt.counselor
            appt.counselor = target
            appt.meeting_link = ""
            appt.counselor_joined_at = None
            appt.save(update_fields=["counselor", "meeting_link",
                                     "counselor_joined_at", "updated_at"])

        label = _appointment_label(appt)
        is_request = appt.status == Appointment.STATUS_PENDING
        why = f' Reason: "{reason}"' if reason else ""
        learner = appt.learner_profile.display_name
        notify(
            recipient=appt.booked_by,
            actor=request.user,
            verb="counseling.reassigned",
            title=f"Your counsellor is now {target.display_name}",
            body=(f"Your {'request' if is_request else 'session'} on {label} moved from "
                  f"{previous.display_name} to {target.display_name}. The time is "
                  "unchanged." + why),
            link_url="/counseling/appointments",
            payload={"appointment_id": appt.id,
                     "previous_counselor_id": previous.id},
            audience_role="STUDENT",
            email=True,
            learner_profile=appt.learner_profile,
        )
        notify(
            recipient=target.user,
            actor=request.user,
            verb="counseling.reassigned",
            title=(f"New request: {learner}" if is_request
                   else f"Session assigned to you: {learner}"),
            body=(f"The ShikshaCom team moved {learner}'s "
                  f"{'request' if is_request else 'session'} on {label} to you."
                  + (" Accept or decline it in Requests." if is_request else "")
                  + why),
            link_url=("/counselor/requests" if is_request
                      else f"/counselor/appointments/{appt.id}"),
            payload={"appointment_id": appt.id},
            audience_role="COUNSELOR",
        )
        notify(
            recipient=previous.user,
            actor=request.user,
            verb="counseling.reassigned",
            title=f"Session moved to another counsellor: {learner}",
            body=(f"The ShikshaCom team moved {learner}'s session on {label} "
                  f"to {target.display_name}. You don't need to do anything." + why),
            link_url="/counselor/appointments",
            payload={"appointment_id": appt.id},
            audience_role="COUNSELOR",
        )
        return Response(AdminAppointmentSerializer(
            appt, context={"request": request}).data)


# =====================================================
# ADMIN — leads (decision D4)
# =====================================================

class AdminAssignLeadView(APIView):
    """POST /counseling/admin/leads/<contact_id>/assign/ {counselor_id, note}

    Hands an ADMISSIONS contact enquiry to an approved counsellor and tells
    them, with the visitor's contact details — the visitor has no account,
    so a counsellor can only reach them by phone or email. Re-posting moves
    the lead to another counsellor. Other topics are refused: support and
    partnership enquiries are not counselling work.
    """

    permission_classes = [IsAdmin]

    def post(self, request, contact_id):
        from content.models import ContactMessage
        from .models import CounsellingLead

        try:
            target_id = int(request.data.get("counselor_id"))
        except (TypeError, ValueError):
            return Response({"detail": "Pick a counsellor."},
                            status=status.HTTP_400_BAD_REQUEST)
        note = (request.data.get("note") or "").strip()[:300]

        with transaction.atomic():
            contact = (ContactMessage.objects.select_for_update()
                       .filter(pk=contact_id).first())
            if contact is None:
                return Response({"detail": "Enquiry not found."},
                                status=status.HTTP_404_NOT_FOUND)
            if contact.topic != ContactMessage.Topic.ADMISSIONS:
                return Response(
                    {"detail": "Only admissions enquiries can go to a counsellor."},
                    status=status.HTTP_400_BAD_REQUEST)
            target = (CounselorProfile.objects.select_related("user")
                      .filter(pk=target_id).first())
            if target is None or target.status != CounselorProfile.STATUS_APPROVED:
                return Response(
                    {"detail": "Leads can only go to an approved counsellor."},
                    status=status.HTTP_400_BAD_REQUEST)
            lead = CounsellingLead.objects.filter(contact=contact).first()
            if lead is not None and lead.counselor_id == target.id:
                return Response(
                    {"detail": f"This enquiry is already with {target.display_name}."},
                    status=status.HTTP_400_BAD_REQUEST)
            if lead is None:
                lead = CounsellingLead(contact=contact)
            lead.counselor = target
            lead.assigned_by = request.user
            lead.note = note
            lead.save()
            if contact.status == ContactMessage.Status.NEW:
                contact.status = ContactMessage.Status.IN_PROGRESS
                contact.save(update_fields=["status"])

        reach = " · ".join(x for x in (contact.phone, contact.email) if x)
        notify(
            recipient=target.user,
            actor=request.user,
            verb="counseling.lead_assigned",
            title=f"New admissions enquiry: {contact.name}",
            body=(f"{contact.name} ({contact.get_role_display()}) asked for help "
                  f"with admissions. Contact: {reach or 'not given'}.\n\n"
                  f'"{contact.message[:500]}"'
                  + (f"\n\nNote from the team: {note}" if note else "")),
            # The console has no Leads screen yet; the bell item carries
            # everything needed to act (GET counselor/leads/ lists them).
            link_url="/counselor/notifications",
            payload={"contact_id": contact.id, "lead_id": lead.id},
            audience_role="COUNSELOR",
        )
        return Response(_lead_row(lead), status=status.HTTP_200_OK)


def _lead_row(lead):
    c = lead.contact
    return {
        "id": lead.id,
        "contact_id": c.id,
        "name": c.name,
        "email": c.email,
        "phone": c.phone,
        "role": c.get_role_display(),
        "message": c.message,
        "received_at": c.created_at,
        "assigned_at": lead.assigned_at,
        "counselor_id": lead.counselor_id,
        "counselor_name": lead.counselor.display_name,
        "note": lead.note,
    }


class CounselorLeadsView(APIView):
    """GET /counseling/counselor/leads/ — the enquiries assigned to me."""

    permission_classes = [IsApprovedCounselor]

    def get(self, request):
        from .models import CounsellingLead
        qs = (CounsellingLead.objects.filter(counselor=request.counselor_profile)
              .select_related("contact", "counselor")[:200])
        return Response({"results": [_lead_row(x) for x in qs]})


# =====================================================
# Reviews + reschedule (workflow §8, §11-Reviews)
# =====================================================

class AppointmentReviewView(APIView):
    """Student rates a COMPLETED session. POST/PUT upsert, DELETE removes.

    Writing here is the only thing that moves CounselorProfile.avg_rating —
    see recalc_counselor_rating() in models.py.
    """

    permission_classes = [IsAuthenticated]

    def _appointment(self, request, appointment_id):
        """The appointment, but only if this account owns it. Scoped by
        booked_by AND by the learner profiles on the account, because a
        parent books for a child and either may come back to rate it."""
        return get_object_or_404(
            Appointment.objects.filter(
                Q(booked_by=request.user)
                | Q(learner_profile__account=request.user)
            ).distinct(),
            pk=appointment_id,
        )

    def get(self, request, appointment_id):
        appt = self._appointment(request, appointment_id)
        review = getattr(appt, "review", None)
        if review is None:
            return Response({"detail": "No review yet."},
                            status=status.HTTP_404_NOT_FOUND)
        return Response(SessionReviewSerializer(review).data)

    def post(self, request, appointment_id):
        appt = self._appointment(request, appointment_id)
        if appt.status != Appointment.STATUS_COMPLETED:
            return Response(
                {"detail": "You can only review a session once it is completed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        review = getattr(appt, "review", None)
        serializer = SessionReviewSerializer(review, data=request.data, partial=bool(review))
        serializer.is_valid(raise_exception=True)
        serializer.save(appointment=appt, counselor=appt.counselor)
        return Response(serializer.data,
                        status=status.HTTP_200_OK if review else status.HTTP_201_CREATED)

    put = post

    def delete(self, request, appointment_id):
        appt = self._appointment(request, appointment_id)
        review = getattr(appt, "review", None)
        if review is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        review.delete()   # model.delete() triggers the rating recompute
        return Response(status=status.HTTP_204_NO_CONTENT)


class CounselorReviewsView(APIView):
    """Public review list for one counsellor — the directory shows it, so
    student names are abbreviated by the serializer."""

    permission_classes = [AllowAny]

    def get(self, request, counselor_id):
        profile = get_object_or_404(
            CounselorProfile, pk=counselor_id,
            status=CounselorProfile.STATUS_APPROVED, is_listed=True,
        )
        reviews = profile.reviews.select_related(
            "appointment", "appointment__learner_profile"
        )
        return Response({
            "avg_rating": float(profile.avg_rating),
            "rating_count": profile.rating_count,
            "results": SessionReviewSerializer(reviews, many=True).data,
        })


def _parse_new_time(request):
    """`scheduled_at` from the body as an aware future datetime, or a 400."""
    raw = request.data.get("scheduled_at")
    if not raw:
        return Response({"detail": "scheduled_at is required."},
                        status=status.HTTP_400_BAD_REQUEST)
    new_at = parse_datetime(raw) if isinstance(raw, str) else raw
    if new_at is None:
        return Response({"detail": "scheduled_at is not a valid datetime."},
                        status=status.HTTP_400_BAD_REQUEST)
    if timezone.is_naive(new_at):
        new_at = timezone.make_aware(new_at)
    if new_at <= timezone.now():
        return Response({"detail": "Pick a time in the future."},
                        status=status.HTTP_400_BAD_REQUEST)
    return new_at


def _move_appointment(appt, new_at, allowed_statuses):
    """Move `appt` to `new_at` under the booking rules and lock.

    Shared by the student's and the counsellor's reschedule so the two can
    never drift: same availability check (weekly windows AND time off), same
    overlap check, same row lock as a fresh booking. Returns
    (appointment, previous_time) or an error Response. Status is left alone —
    a pending request stays a request, a confirmed session stays confirmed.
    """
    # The old check only caught an identical start time, so a 10:30 move
    # into a 10:00-10:45 session, or into a closed day, went through.
    with transaction.atomic():
        counselor = CounselorProfile.objects.select_for_update().get(
            pk=appt.counselor_id)
        appt = Appointment.objects.select_for_update().select_related(
            "counselor__user", "learner_profile", "booked_by").get(pk=appt.pk)
        if appt.status not in allowed_statuses:
            return Response(
                {"detail": "Only an upcoming session can be rescheduled."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not services.inside_availability(counselor, new_at,
                                            appt.duration_minutes):
            return Response(
                {"detail": "That time is outside the counselor's availability."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if services.booking_conflict(counselor, new_at,
                                     appt.duration_minutes,
                                     exclude_id=appt.pk):
            return Response(
                {"detail": "That slot was just taken — pick another time."},
                status=status.HTTP_409_CONFLICT,
            )
        previous = appt.scheduled_at
        appt.scheduled_at = new_at
        appt.save(update_fields=["scheduled_at", "updated_at"])
    return appt, previous


class RescheduleAppointmentView(APIView):
    """Move a pending/confirmed appointment to a new slot.

    Re-validates the target the same way booking does — a slot that is no
    longer open must fail here exactly as it would on a fresh booking, or
    reschedule becomes a way around the availability rules.
    """

    permission_classes = [IsAuthenticated]

    def patch(self, request, appointment_id):
        appt = get_object_or_404(
            Appointment.objects.select_related("counselor__user",
                                               "learner_profile"),
            pk=appointment_id,
        )
        # Profile-scoped like cancel — account ownership alone let a sibling
        # move another child's session.
        if not _owns_appointment(request, appt):
            return Response({"detail": "Not your appointment."},
                            status=status.HTTP_404_NOT_FOUND)
        if appt.status not in (Appointment.STATUS_PENDING,
                               Appointment.STATUS_CONFIRMED):
            return Response(
                {"detail": "Only an upcoming session can be rescheduled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_at = _parse_new_time(request)
        if isinstance(new_at, Response):
            return new_at
        was_pending = appt.status == Appointment.STATUS_PENDING
        if was_pending and new_at < timezone.now() + services.REQUEST_MIN_LEAD:
            return Response(
                {"detail": "Requests need at least 2 hours' notice so your "
                           "counsellor can reply — pick a later time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        moved = _move_appointment(appt, new_at, (Appointment.STATUS_PENDING,
                                                 Appointment.STATUS_CONFIRMED))
        if isinstance(moved, Response):
            return moved
        appt, previous = moved

        new_label = _appointment_label(appt)
        old_label = timezone.localtime(previous).strftime("%a %d %b, %I:%M %p")
        notify(
            recipient=appt.counselor.user,
            actor=request.user,
            verb="counseling.rescheduled",
            title=(f"Request moved: {appt.learner_profile.display_name}"
                   if was_pending else
                   f"Session moved: {appt.learner_profile.display_name}"),
            body=f"Moved from {old_label} to {new_label}.",
            link_url=(f"/counselor/requests" if was_pending
                      else f"/counselor/appointments/{appt.id}"),
            payload={"appointment_id": appt.id,
                     "previous_scheduled_at": previous.isoformat()},
            audience_role="COUNSELOR",
            sms_vars={"title": f"with {appt.learner_profile.display_name}"[:30],
                      "when": timezone.localtime(new_at).strftime("%I:%M %p, %d %b")},
        )

        data = AppointmentSerializer(appt, context={"request": request}).data
        # The spec's "context note for rescheduled sessions" needs the old
        # time; it is not stored, so it is returned with the write.
        data["previous_scheduled_at"] = previous
        return Response(data)


class CounselorRescheduleView(APIView):
    """The counsellor moves a CONFIRMED session to another of their open
    slots, and the student is told. A PENDING request is not moved by the
    counsellor — it is accepted or declined (with a reason) instead."""

    permission_classes = [IsApprovedCounselor]

    def patch(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        if appt.status == Appointment.STATUS_PENDING:
            return Response(
                {"detail": "This is still a request — accept or decline it instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        new_at = _parse_new_time(request)
        if isinstance(new_at, Response):
            return new_at
        moved = _move_appointment(appt, new_at, (Appointment.STATUS_CONFIRMED,))
        if isinstance(moved, Response):
            return moved
        appt, previous = moved

        reason = (request.data.get("reason") or "").strip()[:300]
        new_label = _appointment_label(appt)
        old_label = timezone.localtime(previous).strftime("%a %d %b, %I:%M %p")
        notify(
            recipient=appt.booked_by,
            actor=request.user,
            verb="counseling.rescheduled",
            title=f"Session moved by {appt.counselor.display_name}",
            body=(f"Your session moved from {old_label} to {new_label}."
                  + (f' Reason: "{reason}"' if reason else "")
                  + " If the new time doesn't suit you, reschedule or cancel "
                    "from My sessions."),
            link_url="/counseling/appointments",
            payload={"appointment_id": appt.id,
                     "previous_scheduled_at": previous.isoformat()},
            audience_role="STUDENT",
            email=True,
            sms_vars={"title": f"with {appt.counselor.display_name}"[:30],
                      "when": timezone.localtime(appt.scheduled_at).strftime(
                          "%I:%M %p, %d %b")},
            learner_profile=appt.learner_profile,
        )
        data = AppointmentSerializer(appt, context={"request": request}).data
        data["previous_scheduled_at"] = previous
        return Response(data)


class CounselorOwnSlotsView(APIView):
    """The counsellor's own open slots, for picking a reschedule time.

    The public slots route 404s an unlisted counsellor, and a counsellor's
    reschedule must not depend on being listed in the directory.
    """

    permission_classes = [IsApprovedCounselor]

    def get(self, request):
        try:
            days = min(max(1, int(request.query_params.get("days", 21))), 60)
        except (TypeError, ValueError):
            days = 21
        profile = request.counselor_profile
        slots = services.bookable_slots(profile, days=days)
        return Response({
            "duration_minutes": profile.session_duration_minutes,
            "slots": [timezone.localtime(x).isoformat() for x in slots],
        })


def _time_off_row(t, clashes=None):
    row = {"id": t.id, "start_date": t.start_date.isoformat(),
           "end_date": t.end_date.isoformat(), "note": t.note}
    if clashes is not None:
        row["clashes"] = clashes
    return row


def _sessions_inside(counselor, start_date, end_date):
    """Pending/confirmed sessions whose local date falls in the range —
    returned so the console can say 'these are still booked'."""
    tz = timezone.get_current_timezone()
    lo = timezone.make_aware(datetime.combine(start_date, time.min), tz)
    hi = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min), tz)
    qs = Appointment.objects.filter(
        counselor=counselor, status__in=services.HOLDING_STATUSES,
        scheduled_at__gte=lo, scheduled_at__lt=hi,
    ).select_related("learner_profile").order_by("scheduled_at")
    return [{"id": a.id, "status": a.status,
             "scheduled_at": timezone.localtime(a.scheduled_at).isoformat(),
             "learner": a.learner_profile.display_name} for a in qs]


class TimeOffView(APIView):
    """List current/upcoming time off, or add a range."""

    permission_classes = [IsApprovedCounselor]

    def get(self, request):
        today = timezone.localdate()
        rows = CounselorTimeOff.objects.filter(
            counselor=request.counselor_profile, end_date__gte=today)
        return Response({"results": [
            _time_off_row(t, _sessions_inside(t.counselor, t.start_date, t.end_date))
            for t in rows]})

    def post(self, request):
        start = parse_date(str(request.data.get("start_date") or ""))
        end = parse_date(str(request.data.get("end_date") or "")) or start
        if start is None:
            return Response({"detail": "Pick the first day you're away."},
                            status=status.HTTP_400_BAD_REQUEST)
        if end < start:
            return Response({"detail": "The last day can't be before the first."},
                            status=status.HTTP_400_BAD_REQUEST)
        if start < timezone.localdate():
            return Response({"detail": "Time off can't start in the past."},
                            status=status.HTTP_400_BAD_REQUEST)
        if (end - start).days > 365:
            return Response({"detail": "Time off can be at most a year at a time."},
                            status=status.HTTP_400_BAD_REQUEST)
        t = CounselorTimeOff.objects.create(
            counselor=request.counselor_profile, start_date=start, end_date=end,
            note=(request.data.get("note") or "").strip()[:120],
        )
        return Response(
            _time_off_row(t, _sessions_inside(t.counselor, start, end)),
            status=status.HTTP_201_CREATED)


class TimeOffDeleteView(APIView):
    permission_classes = [IsApprovedCounselor]

    def delete(self, request, time_off_id):
        t = get_object_or_404(CounselorTimeOff, pk=time_off_id,
                              counselor=request.counselor_profile)
        t.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# =====================================================
# Counsellor console: booking requests (workflow §11 "Requests")
# =====================================================

def _booking_needs_approval():
    """Read the flag defensively.

    GlobalSettings is a singleton that may not exist yet on a fresh install,
    and a missing row must NOT silently turn approval on — that would leave
    students waiting on a queue nobody is watching.
    """
    try:
        from global_settings.models import GlobalSettings
        gs = GlobalSettings.objects.first()
        return bool(gs and gs.counselling_booking_requires_approval)
    except Exception:
        return False


class CounselorRequestActionView(APIView):
    """Counsellor approves or declines a PENDING booking.

    Declining requires a reason: the student is told their session is not
    happening, and "no reason given" is a worse experience than the three
    seconds it costs to type one.
    """

    permission_classes = [IsAuthenticated, IsApprovedCounselor]

    ACTIONS = ("approve", "decline")

    def post(self, request, appointment_id, action):
        # Only the two named actions. Anything else used to fall through to
        # the decline branch, so a typo'd URL rejected a real booking.
        if action not in self.ACTIONS:
            return Response({"detail": "Unknown action."},
                            status=status.HTTP_404_NOT_FOUND)
        # IsApprovedCounselor attaches this — same idiom as every other
        # counsellor view in this file.
        profile = request.counselor_profile
        with transaction.atomic():
            # Lock like booking does: approve re-checks the slot, and two
            # tabs approving two overlapping requests must not both pass.
            CounselorProfile.objects.select_for_update().get(pk=profile.pk)
            appt = get_object_or_404(
                Appointment.objects.select_for_update()
                .select_related("learner_profile", "booked_by"),
                pk=appointment_id, counselor=profile,
            )
            if appt.status != Appointment.STATUS_PENDING:
                return Response(
                    {"detail": "Only a pending request can be approved or declined."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if action == "approve":
                # Re-check the slot: it has been sitting in a queue, and the
                # counsellor may have booked over it in the meantime.
                if services.booking_conflict(profile, appt.scheduled_at,
                                             appt.duration_minutes,
                                             exclude_id=appt.pk):
                    return Response(
                        {"detail": "That slot is no longer free — ask the student "
                                   "to pick another time."},
                        status=status.HTTP_409_CONFLICT,
                    )
                appt.status = Appointment.STATUS_CONFIRMED
                appt.save(update_fields=["status", "updated_at"])
            else:
                reason = (request.data.get("reason") or "").strip()
                if not reason:
                    return Response(
                        {"detail": "Tell the student why — a reason is required."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                appt.status = Appointment.STATUS_REJECTED
                appt.cancel_reason = reason[:300]
                appt.cancelled_by = request.user
                appt.save(update_fields=["status", "cancel_reason",
                                         "cancelled_by", "updated_at"])

        label = _appointment_label(appt)
        sms_when = timezone.localtime(appt.scheduled_at).strftime("%I:%M %p, %d %b")
        # This call used to pass `user=` to a function whose first parameter
        # is `recipient`; the TypeError was swallowed by a bare except, so no
        # student was ever told their request was answered. It is no longer
        # wrapped: notify() already degrades channel failures internally,
        # and a programming error here must fail tests, not vanish.
        if action == "approve":
            notify(
                recipient=appt.booked_by,
                actor=request.user,
                verb="counseling.booking_approved",
                title=f"Session confirmed with {profile.display_name}",
                body=f"{profile.display_name} accepted your request for {label}.",
                link_url=f"/counseling/appointments/{appt.id}",
                payload={"appointment_id": appt.id},
                audience_role="STUDENT",
                sms_vars={"title": f"with {profile.display_name}"[:30],
                          "when": sms_when},
                learner_profile=appt.learner_profile,
            )
        else:
            notify(
                recipient=appt.booked_by,
                actor=request.user,
                verb="counseling.booking_declined",
                title=f"{profile.display_name} can't take this session",
                body=f"Your request for {label} was declined: {appt.cancel_reason}",
                link_url="/counseling/history",
                payload={"appointment_id": appt.id},
                audience_role="STUDENT",
                learner_profile=appt.learner_profile,
            )

        return Response(AppointmentSerializer(appt, context={"request": request}).data)


# =====================================================
# In-app session room (decision D1) — see counseling/room.py
# =====================================================

class StudentJoinRoomView(APIView):
    """POST /api/counseling/appointments/<id>/join/ — the learner side.
    Same ownership rule as cancel/reschedule: a sibling on the account
    cannot enter another child's session."""

    permission_classes = [IsAuthenticated]

    def post(self, request, appointment_id):
        from . import room

        appt = get_object_or_404(
            Appointment.objects.select_related("counselor", "learner_profile"),
            pk=appointment_id,
        )
        if not _owns_appointment(request, appt):
            return Response({"detail": "Not your appointment."},
                            status=status.HTTP_404_NOT_FOUND)
        why = room.refusal(appt)
        if why:
            return Response({"detail": why}, status=status.HTTP_403_FORBIDDEN)
        payload = room.mint(appt, request.user, as_counselor=False)
        room.stamp_join(appt, as_counselor=False)
        return Response(payload)


class CounselorJoinRoomView(APIView):
    """POST /api/counseling/counselor/appointments/<id>/join/ — the
    counsellor side, for their own appointment only."""

    permission_classes = [IsApprovedCounselor]

    def post(self, request, appointment_id):
        from . import room

        appt = _own_appointment(request, appointment_id)
        why = room.refusal(appt)
        if why:
            return Response({"detail": why}, status=status.HTTP_403_FORBIDDEN)
        payload = room.mint(appt, request.user, as_counselor=True)
        room.stamp_join(appt, as_counselor=True)
        return Response(payload)


# =====================================================
# Case-scoped messaging (decision D2) — see counseling/messaging.py
# =====================================================

def _message_rows(qs, viewer_is_counselor):
    return [{
        "id": m.id,
        "body": m.body,
        "created_at": m.created_at,
        "mine": m.from_counselor == viewer_is_counselor,
        "read_at": m.read_at,
    } for m in qs]


def _messages_response(request, appt, as_counselor):
    from . import messaging
    from .models import CaseMessage

    if not messaging.enabled():
        return Response({"detail": "Messaging isn't switched on yet."},
                        status=status.HTTP_404_NOT_FOUND)
    counselor, lp = appt.counselor, appt.learner_profile
    qs = messaging.thread(counselor, lp)

    if request.method == "GET":
        # Reading marks the OTHER side's messages read — never your own.
        qs.filter(from_counselor=not as_counselor, read_at__isnull=True).update(
            read_at=timezone.now())
        return Response({
            "results": _message_rows(qs.select_related(None), as_counselor),
            "closed_reason": messaging.closed_reason(counselor, lp),
            "counterpart": lp.display_name if as_counselor else counselor.display_name,
        })

    body = (request.data.get("body") or "").strip()
    if not body:
        return Response({"detail": "Write something first."},
                        status=status.HTTP_400_BAD_REQUEST)
    if len(body) > messaging.MAX_LEN:
        return Response({"detail": f"Keep it under {messaging.MAX_LEN} characters."},
                        status=status.HTTP_400_BAD_REQUEST)
    why = messaging.closed_reason(counselor, lp)
    if why:
        return Response({"detail": why}, status=status.HTTP_403_FORBIDDEN)
    if messaging.rate_limited(request.user):
        return Response({"detail": "You're sending messages too quickly — wait a minute."},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)

    msg = CaseMessage.objects.create(
        counselor=counselor, learner_profile=lp, sender=request.user,
        from_counselor=as_counselor, body=body)
    preview = body if len(body) <= 120 else body[:117] + "…"
    if as_counselor:
        notify(
            recipient=appt.booked_by, actor=request.user,
            verb="counseling.message",
            title=f"New message from {counselor.display_name}",
            body=preview,
            link_url=f"/counseling/appointments/{appt.id}",
            payload={"appointment_id": appt.id, "action": "messages"},
            audience_role="STUDENT", learner_profile=lp,
        )
    else:
        notify(
            recipient=counselor.user, actor=request.user,
            verb="counseling.message",
            title=f"New message from {lp.display_name}",
            body=preview,
            link_url=f"/counselor/appointments/{appt.id}",
            payload={"appointment_id": appt.id, "action": "messages"},
            audience_role="COUNSELOR",
        )
    return Response(_message_rows([msg], as_counselor)[0],
                    status=status.HTTP_201_CREATED)


class StudentMessagesView(APIView):
    """GET/POST /api/counseling/appointments/<id>/messages/ — the thread with
    this appointment's counsellor, for the learner it belongs to."""

    permission_classes = [IsAuthenticated]

    def _appt(self, request, appointment_id):
        appt = get_object_or_404(
            Appointment.objects.select_related("counselor__user", "learner_profile",
                                               "booked_by"),
            pk=appointment_id,
        )
        return appt if _owns_appointment(request, appt) else None

    def get(self, request, appointment_id):
        appt = self._appt(request, appointment_id)
        if appt is None:
            return Response({"detail": "Not your appointment."}, status=status.HTTP_404_NOT_FOUND)
        return _messages_response(request, appt, as_counselor=False)

    post = get


class CounselorMessagesView(APIView):
    """GET/POST /api/counseling/counselor/appointments/<id>/messages/."""

    permission_classes = [IsApprovedCounselor]

    def get(self, request, appointment_id):
        appt = _own_appointment(request, appointment_id)
        return _messages_response(request, appt, as_counselor=True)

    post = get
