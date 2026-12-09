# skills/cancel_views.py
#
# The learner's side of the cancellation policy (rules: skills/cancellation.py):
#
#   GET  /skill/sessions/<id>/cancel/            what cancelling now would mean
#   POST /skill/sessions/<id>/cancel/            cancel (free or late)
#   POST /skill/sessions/<id>/reschedule/        the one free move to another slot
#   POST /skill/sessions/<id>/report-no-show/    the teacher didn't turn up
#   POST /skill/sessions/<id>/refund-received/   the teacher's refund arrived
#
# Cancelling used to stop at the teacher's confirmation: a CONFIRMED session
# returned 409 "message the expert", while the learner's cancel screen
# promised a 12-hour notice window and a free reschedule that nothing behind
# it implemented. Both now exist, and the window is the teacher's own choice.

from django.db import transaction
from django.utils import timezone

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.auth_flow import get_active_profile

from . import cancellation as policy
from .models import ExpertProfile, SkillSession
from .notifications import push_skill_bell
from .teacher_views import free_slot, mark_slot_booked, slot_is_open


def _learner_session(request, session_id):
    """(session, error_response). The session is the active learner's own."""
    learner = get_active_profile(request)
    if learner is None:
        return None, Response({"detail": "Select a learner profile first."},
                              status=status.HTTP_403_FORBIDDEN)
    session = (SkillSession.objects.select_related("expert")
               .filter(id=session_id, learner_profile=learner).first())
    if session is None:
        return None, Response({"detail": "Session not found."}, status=status.HTTP_404_NOT_FOUND)
    return session, None


def _refusal(message, session, code=status.HTTP_409_CONFLICT):
    return Response({"detail": message, "status": session.status,
                     **policy.learner_view(session)}, status=code)


class StudentCancelSessionView(APIView):
    """GET says what cancelling now would mean (free or late, the deadline,
    whether the free reschedule is on offer). POST cancels."""

    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        session, err = _learner_session(request, session_id)
        if err:
            return err
        return Response({"status": session.status, **policy.learner_view(session)})

    def post(self, request, session_id):
        session, err = _learner_session(request, session_id)
        if err:
            return err

        if session.status == SkillSession.STATUS_CANCELLED:
            return Response({"status": session.status, **policy.learner_view(session)})  # idempotent

        now = timezone.now()
        if not policy.can_learner_cancel(session, now):
            if session.status in policy.LIVE_BOOKING:
                return _refusal("This session has already started, so it can't be cancelled.", session)
            return _refusal("This session can't be cancelled any more.", session)

        was_confirmed = session.status in policy.LIVE_BOOKING
        late = policy.is_late(session, now)
        reason = str(request.data.get("reason") or "").strip()[:500]

        session.status = SkillSession.STATUS_CANCELLED
        session.cancelled_by = SkillSession.CANCELLED_BY_LEARNER
        session.cancelled_at = now
        session.cancel_reason = reason
        session.late_cancel = late
        fields = ["status", "cancelled_by", "cancelled_at", "cancel_reason", "late_cancel", "updated_at"]
        # A late cancellation lets the teacher keep a payment; a free one
        # entitles the learner to it back.
        if was_confirmed and not late and session.payment_status == SkillSession.PAYMENT_PAID:
            session.refund_due = True
            fields.append("refund_due")
        if late:
            fields += policy.record_penalty(session, SkillSession.PENALTY_LEARNER,
                                            SkillSession.PENALTY_LATE_CANCEL, now)
        # A pending teacher proposal held no slot of its own; only the
        # original booking's slot is released.
        if session.proposed_slot_key:
            session.proposed_slot_key = ""
            session.proposed_scheduled_for = None
            fields += ["proposed_slot_key", "proposed_scheduled_for"]
        session.save(update_fields=fields)

        if session.slot_key:
            free_slot(session.expert, session.slot_key)
        push_skill_bell(session, "cancelled", actor=request.user)
        return Response({"status": session.status, **policy.learner_view(session)})


class StudentRescheduleSessionView(APIView):
    """POST {slot_key} — move a confirmed session to another open slot on the
    teacher's grid. Once per session, any time before it starts; it never
    counts against the learner. The teacher is told, and can still cancel or
    propose another time through their own flow."""

    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        session, err = _learner_session(request, session_id)
        if err:
            return err
        if not policy.can_learner_reschedule(session):
            if session.learner_rescheduled:
                return _refusal("You've already used the free reschedule for this session.", session)
            return _refusal("Only a confirmed session that hasn't started can be moved.", session)

        new_slot = str(request.data.get("slot_key") or "").strip()
        if not new_slot:
            return _refusal("Pick a new time.", session, status.HTTP_400_BAD_REQUEST)
        if new_slot == session.slot_key:
            return _refusal("That's the time it's already booked for.", session, status.HTTP_400_BAD_REQUEST)

        from .views import _slot_to_datetime

        with transaction.atomic():
            # Same lock as booking (views.CreateOrderView): availability_slots
            # is a read-modify-write JSONField.
            expert = ExpertProfile.objects.select_for_update().get(id=session.expert_id)
            if not slot_is_open(expert, new_slot):
                return _refusal("That time is no longer available. Please pick another.",
                                session, status.HTTP_400_BAD_REQUEST)
            if session.slot_key:
                free_slot(expert, session.slot_key)
            mark_slot_booked(expert, new_slot)
            session.slot_key = new_slot
            session.scheduled_for = _slot_to_datetime(new_slot)
            session.learner_rescheduled = True
            session.save(update_fields=["slot_key", "scheduled_for", "learner_rescheduled", "updated_at"])

        push_skill_bell(session, "learner_rescheduled", actor=request.user)
        return Response({"status": session.status, "scheduled_for": session.scheduled_for,
                         **policy.learner_view(session)})


class StudentReportTeacherNoShowView(APIView):
    """POST — the teacher never opened the room. Counts as a strike against
    the teacher; the session is marked as not held and a paid one is owed
    back."""

    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        session, err = _learner_session(request, session_id)
        if err:
            return err
        if session.teacher_no_show:
            return Response({"status": session.status, **policy.learner_view(session)})  # idempotent
        now = timezone.now()
        if not policy.can_report_teacher_no_show(session, now):
            if session.started_at:
                return _refusal("The teacher started this class, so it can't be reported as a no-show.", session)
            return _refusal(
                f"You can report this from {int(policy.TEACHER_NO_SHOW_GRACE.total_seconds() // 60)} "
                "minutes after the start time, if the teacher hasn't started the class.", session)

        was_confirmed = session.status == SkillSession.STATUS_CONFIRMED
        session.teacher_no_show = True
        session.teacher_no_show_reported_at = now
        session.status = SkillSession.STATUS_LAPSED
        fields = ["teacher_no_show", "teacher_no_show_reported_at", "status", "updated_at"]
        if session.payment_status == SkillSession.PAYMENT_PAID:
            session.refund_due = True
            fields.append("refund_due")
        fields += policy.record_penalty(session, SkillSession.PENALTY_EXPERT,
                                        SkillSession.PENALTY_NO_SHOW, now)
        session.save(update_fields=fields)
        if was_confirmed and session.slot_key:
            free_slot(session.expert, session.slot_key)
        push_skill_bell(session, "teacher_no_show", actor=request.user)
        return Response({"status": session.status, **policy.learner_view(session)})


class StudentRefundReceivedView(APIView):
    """POST — the learner confirms the teacher's refund arrived."""

    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        session, err = _learner_session(request, session_id)
        if err:
            return err
        if not session.refund_due:
            return _refusal("No refund is owed on this session.", session)
        if not session.refund_received_at:
            session.refund_received_at = timezone.now()
            session.save(update_fields=["refund_received_at", "updated_at"])
            push_skill_bell(session, "refund_received", actor=request.user)
        return Response({"status": session.status, **policy.learner_view(session)})
