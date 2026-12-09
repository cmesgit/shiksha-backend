"""Admin view of the Skill Dev cancellation policy's penalties (skills/cancellation.py).

GET  /api/skill/admin/strikes/?party=&show=&q=
     -> {rules, counts, people[], records[]}
     people:  everyone with at least one ACTIVE penalty (last 30 days, not
              waived), with what it has triggered right now — a teacher's
              "Cancels often" / directory hide, a learner's booking pause.
     records: the individual penalties, newest first (capped).
POST /api/skill/admin/strikes/<session_id>/  {"action": "waive" | "restore"}
     -> {record, standing}

Waiving is the policy's escape hatch for emergencies and mistaken reports
(Terms §26 promises it). It only flips `penalty_waived`, so it is fully
reversible and the session's own history (who cancelled, when, why) stays as
it was. Every standing figure here comes from cancellation.py's own helpers,
so this screen cannot disagree with what the learner and teacher see.
"""
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdmin

from . import cancellation as policy
from .models import SkillSession

RECORD_CAP = 300


def _learner_name(lp):
    return lp.display_name or lp.full_name or lp.account.email


def _record(s):
    expert_name = s.expert.display_name()
    learner_name = _learner_name(s.learner_profile) if s.learner_profile_id else "—"
    against_expert = s.penalty_party == SkillSession.PENALTY_EXPERT
    return {
        "session_id":    str(s.id),
        "party":         s.penalty_party,          # "expert" | "learner"
        "kind":          s.penalty_kind,           # "late_cancel" | "no_show"
        "at":            s.penalty_at,
        "waived":        s.penalty_waived,
        "person": {
            "key":   str(s.expert_id if against_expert else s.learner_profile_id),
            "name":  expert_name if against_expert else learner_name,
        },
        "other":         learner_name if against_expert else expert_name,
        "scheduled_for": s.scheduled_for,
        "status":        s.status,
        "cancelled_by":  s.cancelled_by or None,
        "cancel_reason": s.cancel_reason or "",
        "teacher_no_show": s.teacher_no_show,
        "refund_due":    s.refund_due,
        "refund_received_at": s.refund_received_at,
    }


def _standing(s, now):
    if s.penalty_party == SkillSession.PENALTY_EXPERT:
        st = policy.teacher_standing(s.expert, now)
        return {"active": st["strikes"], "cancels_often": st["cancels_often"],
                "hidden_until": st["hidden_until"], "paused_until": None}
    st = policy.learner_standing(s.learner_profile, now)
    return {"active": st["marks"], "cancels_often": False,
            "hidden_until": None, "paused_until": st["paused_until"]}


class AdminStrikesView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request):
        now = timezone.now()
        party = request.query_params.get("party") or ""
        show = request.query_params.get("show") or "active"
        q = (request.query_params.get("q") or "").strip()

        base = (SkillSession.objects
                .exclude(penalty_party="")
                .select_related("expert__teacher_profile__user", "learner_profile__account"))
        if party in (SkillSession.PENALTY_EXPERT, SkillSession.PENALTY_LEARNER):
            base = base.filter(penalty_party=party)

        recent = base.filter(penalty_at__gte=now - policy.WINDOW)
        active = recent.filter(penalty_waived=False)

        # ── people with an active penalty, and what it has triggered ──
        people, seen = [], set()
        for s in active.order_by("-penalty_at"):
            key = (s.penalty_party, s.expert_id if s.penalty_party == "expert" else s.learner_profile_id)
            if key in seen:
                continue
            seen.add(key)
            rec = _record(s)
            people.append({
                "party": s.penalty_party,
                "key": rec["person"]["key"],
                "name": rec["person"]["name"],
                "email": (s.expert.teacher_profile.user.email if s.penalty_party == "expert"
                          else s.learner_profile.account.email),
                "last_at": s.penalty_at,
                **_standing(s, now),
            })
        if q:
            ql = q.lower()
            people = [p for p in people if ql in p["name"].lower() or ql in (p["email"] or "").lower()]
        people.sort(key=lambda p: (-p["active"], -(p["last_at"].timestamp() if p["last_at"] else 0)))

        # ── individual records ──
        recs = {"active": active, "waived": recent.filter(penalty_waived=True)}.get(show, base)
        if q:
            # Match the person the penalty is AGAINST — not whoever was on the
            # other side of the session, or searching a teacher's name would
            # also list the marks of every learner who booked them.
            expert_match = (Q(expert__teacher_profile__user__email__icontains=q)
                            | Q(expert__teacher_profile__user__first_name__icontains=q)
                            | Q(expert__teacher_profile__user__last_name__icontains=q)
                            | Q(expert__teacher_profile__user__learner_profiles__display_name__icontains=q))
            learner_match = (Q(learner_profile__account__email__icontains=q)
                             | Q(learner_profile__display_name__icontains=q)
                             | Q(learner_profile__full_name__icontains=q))
            recs = recs.filter(
                (Q(penalty_party=SkillSession.PENALTY_EXPERT) & expert_match)
                | (Q(penalty_party=SkillSession.PENALTY_LEARNER) & learner_match)
            ).distinct()
        records = [_record(s) for s in recs.order_by("-penalty_at")[:RECORD_CAP]]

        return Response({
            "rules": {
                "window_days": policy.WINDOW.days,
                "teacher_warn_at": policy.TEACHER_WARN_AT,
                "teacher_hide_at": policy.TEACHER_HIDE_AT,
                "teacher_hide_days": policy.TEACHER_HIDE_FOR.days,
                "learner_pause_at": policy.LEARNER_PAUSE_AT,
                "learner_pause_days": policy.LEARNER_PAUSE_FOR.days,
            },
            "counts": {
                "teachers": sum(1 for p in people if p["party"] == "expert"),
                "learners": sum(1 for p in people if p["party"] == "learner"),
                "hidden": sum(1 for p in people if p["hidden_until"]),
                "paused": sum(1 for p in people if p["paused_until"]),
                "waived_30d": recent.filter(penalty_waived=True).count(),
            },
            "people": people,
            "records": records,
        })


class AdminStrikeActionView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def post(self, request, session_id):
        action = request.data.get("action")
        if action not in ("waive", "restore"):
            raise ValidationError({"action": "Use 'waive' or 'restore'."})
        s = (SkillSession.objects
             .select_related("expert__teacher_profile__user", "learner_profile__account")
             .filter(id=session_id).exclude(penalty_party="").first())
        if s is None:
            raise NotFound("No strike or mark on that session.")
        s.penalty_waived = action == "waive"
        s.save(update_fields=["penalty_waived"])
        return Response({"record": _record(s), "standing": _standing(s, timezone.now())})
