"""Quiz API views: teachers build quizzes, students take them.

URLs are in quizzes/urls.py. Roughly in file order:

- Teacher side: create a quiz, add questions (one or in bulk), set sections,
  submit it for admin review, assign it to a batch, duplicate, delete, stats.
  A quiz becomes visible to students only when it is assigned
  (`is_assigned`), not when it is published.
- Student side: dashboard, start an attempt, check an answer, submit, see
  results, chapter practice.
- Admin side: the question bank and the quiz review queue.
- Public Quiz Hub: the only anonymous endpoints, near the end of the file.

Who may see a quiz is decided in quizzes/visibility.py, not here. Note that
quizzes use a different batch rule from materials and assignments: a learner
with no batch sees only course-wide quizzes. Use `visible_quiz_q()` rather
than writing the rule again.
"""
import json
import logging
import uuid
from datetime import timedelta

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Prefetch
from rest_framework.exceptions import PermissionDenied
from rest_framework import generics
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import status
from rest_framework.exceptions import ValidationError, APIException
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.pagination import PageNumberPagination

logger = logging.getLogger(__name__)

from accounts.permissions import IsEmailVerified, IsAdmin, require_teacher_context, IsTeacherContext, _in_teacher_context
from courses.chapter_tags import (
    attach_chapter_tags, serialize_tags, set_tags, tags_for,
)
from accounts.auth_flow import get_active_profile
from enrollments.models import Enrollment
from enrollments.services import active_batch_id, active_batch_ids
from django.db import models
from django.db.models import (
    Count, Avg, Max, Min, Q, Case, When, Value, F,
    FloatField, IntegerField, OuterRef, Subquery,
)
from django.db.models.functions import Coalesce

from courses.board_display import board_name_via
from courses.models import Subject, TeachingAssignment
from courses.services import teaches_subject

from .models import (
    Quiz, QuizSection, QuizAttempt, Question, Choice, StudentAnswer,
    PracticeSession, PracticeAnswer, QuestionTag, PracticeSet,
    PublicAttempt, PublicAttemptAnswer,
)
from .visibility import (
    batch_scope_q, batch_scope_q_across_courses, learner_may_see_quiz,
)
from .permissions import IsPublicQuizHubEnabled
from .public_insights import build_summary
from .serializers import (
    QuizCreateSerializer,
    QuestionCreateSerializer,
    BulkQuestionCreateSerializer,
    QuizDashboardSerializer,
    QuizAssignSerializer,
    QuizSectionSerializer,
    QuizSubmitSerializer,
    QuizDetailSerializer,
    QuizDetailTeacherSerializer,
    QuizResultSerializer,
    TeacherQuizAnalyticsSerializer,
    TeacherQuizAttemptSerializer,
    BankQuestionSerializer,
    QuestionBankStateSerializer,
    AdminQuizListSerializer,
    AdminQuizDetailSerializer,
    AdminQuizReviewActionSerializer,
    AdminBankQuestionWriteSerializer,
    AdminQuestionTagSerializer,
    PracticeSetCardSerializer,
    PracticeSetDetailSerializer,
    PublicRailSerializer,
    QuestionPublicSerializer,
    AdminPracticeSetSerializer,
    PublicAttemptReviewSerializer,
    PublicAttemptSubmitSerializer,
    _bank_question_usage,
    _tags_with_counts,
)


# Every teacher-facing "how did the class do" aggregate must count only
# SUBMITTED attempts. A PENDING row is a student who opened the quiz and
# closed the tab: it carries score=0 and no answers, so including it dragged
# `average_score` toward zero and inflated `total_attempts`. The analytics
# screen (TeacherQuizAnalyticsView) has always filtered on SUBMITTED, so the
# quiz card and its own analytics page disagreed on the same quiz — the card
# read "avg 6.8 · 4 attempts" where analytics read "90% over 3".
_SUBMITTED_ATTEMPTS = Q(attempts__status=QuizAttempt.STATUS_SUBMITTED)


def _assert_learner_may_see_quiz(learner, quiz):
    """Raises Http404 unless `quiz`'s batch scope includes this learner.

    StartQuizView, QuizDetailView and SubmitQuizView resolve a quiz by UUID
    with only `is_assigned` + subscription checks — same shape assignments'
    per-object endpoints had before _assert_learner_may_see_assignment. Now
    that QuizCreateSerializer actually sets Quiz.batch (see its model-field
    comment), a batch-scoped quiz needs the same isolation or a Batch-B
    student who has/guesses the UUID can start, view and submit a
    Batch-A-only quiz. Course-wide quizzes are unaffected.

    Delegates to quizzes/visibility.py so the per-object rule and the
    queryset rule can never drift; that module handles the M2M `batches`
    plus the legacy `batch` FK fallback.

    404 rather than 403, matching the assignments precedent: a quiz scoped
    to a class the learner isn't in shouldn't be confirmed to exist.
    """
    if not learner_may_see_quiz(learner, quiz):
        raise Http404


def _attempt_learner_name(attempt):
    """Display name for the learner who took an attempt.

    Prefers the attempt's OWN learner_profile (so a teacher sees which
    child on a shared account took it); falls back to the account's
    default profile for legacy rows, then to the username.
    """
    lp = attempt.learner_profile or attempt.student.default_learner_profile()
    if lp:
        name = (lp.full_name or "").strip() or (lp.display_name or "").strip()
        if name:
            return name
    return attempt.student.username or attempt.student.email


# =====================================================
# TEACHER VIEWS
# =====================================================

class CreateQuizView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        require_teacher_context(request)

        serializer = QuizCreateSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        quiz = serializer.save()

        return Response(
            {"id": quiz.id, "detail": "Quiz created successfully."},
            status=status.HTTP_201_CREATED,
        )


class TeacherUpdateQuizView(APIView):
    """
    PATCH /teacher/quizzes/:pk/

    Edit a draft/rejected quiz's meta (title, quiz_type, time_limit_minutes)
    from the builder. Same owner + is_editable gate as every other
    quiz-mutation view in this file; questions are edited via
    BulkAddQuestionsView.put(), not here.
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(Quiz, pk=pk)

        if quiz.created_by != request.user:
            raise PermissionDenied("Not authorized for this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        if not quiz.is_editable:
            raise ValidationError(
                "This quiz can no longer be edited (it has been submitted, "
                "approved, or published)."
            )

        serializer = QuizCreateSerializer(
            quiz,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        # subject is immutable once created — never allow it to move quizzes
        # between subjects via this endpoint.
        serializer.validated_data.pop("subject", None)
        serializer.save()

        return Response(
            {"id": quiz.id, "detail": "Quiz updated successfully."},
            status=status.HTTP_200_OK,
        )


def recalc_total_marks(quiz):
    """Resync `Quiz.total_marks` with the questions actually on the paper.

    This used to happen in exactly ONE place — SubmitQuizForReviewView — which
    was fine while every quiz reached students through submit-for-review.
    Phase 1 replaced that route with assign/, and Phase 5b pointed the builder
    at it, so nothing recomputed the field any more: every quiz created through
    the new flow kept the model default of 0.

    That is not cosmetic. `total_marks` is the DENOMINATOR for six different
    score percentages (QuizDashboardSerializer.get_best_score, the student
    result and analytics views, the teacher roster). Each one guards against a
    zero denominator by bailing out, so the symptom is a silently blank or
    absent percentage rather than an error — a student's best score simply
    stopped being reported.

    Called wherever the question set changes, which is the only thing that can
    move this number.
    """
    total = quiz.questions.aggregate(total=models.Sum("marks"))["total"] or 0
    if quiz.total_marks != total:
        quiz.total_marks = total
        quiz.save(update_fields=["total_marks", "updated_at"])
    return total


class AddQuestionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(Quiz, pk=pk)

        if quiz.created_by != request.user:
            raise PermissionDenied("Not authorized for this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        if not quiz.is_editable:
            raise ValidationError(
                "This quiz can no longer be edited (it has been submitted, "
                "approved, or published)."
            )

        serializer = QuestionCreateSerializer(
            data=request.data,
            context={"quiz": quiz},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {"detail": "Question added successfully."},
            status=status.HTTP_201_CREATED,
        )


def _assert_structure_unchanged(cleaned, existing_by_id, payload):
    """Refuse (409) any builder save that would re-grade or orphan answers
    already on record. See the caller for why. Raises with one readable
    sentence naming the first thing that changed."""
    def refuse(msg):
        raise QuizStructureLocked(
            f"Students have already answered this quiz, so {msg} "
            "You can still fix wording. To change the paper itself, "
            "duplicate the quiz and edit the copy.")

    sent_ids = {q["id"] for q in cleaned if q["id"]}
    if any(not q["id"] for q in cleaned) or len(payload) != len(cleaned):
        refuse("questions can no longer be added.")
    if sent_ids != set(existing_by_id):
        refuse("questions can no longer be removed.")
    for n, q in enumerate(cleaned, start=1):
        question = existing_by_id[q["id"]]
        if q["marks"] != question.marks:
            refuse(f"question {n}'s marks can no longer change.")
        current = {str(c.id): c for c in question.choices.all()}
        sent = q["choices"]
        if (len(sent) != len(current)
                or any(c.get("id") not in current for c in sent)):
            refuse(f"question {n}'s options can no longer be added or removed.")
        if any(c["is_correct"] != current[c["id"]].is_correct for c in sent):
            refuse(f"question {n}'s correct answer can no longer change.")


class QuizStructureLocked(APIException):
    status_code = 409
    default_detail = "This quiz's structure is locked."
    default_code = "structure_locked"


class BulkAddQuestionsView(APIView):
    """
    POST /teacher/quizzes/:pk/questions/bulk/

    Accepts { "questions": [ {text, marks, explanation, topic, difficulty,
    choices:[{text, is_correct}]}, ... ] } and creates them all in one
    transaction. Used by the bulk-paste importer and the "add from bank"
    drawer in the quiz builder.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(Quiz, pk=pk)

        if quiz.created_by != request.user:
            raise PermissionDenied("Not authorized for this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        if not quiz.is_editable:
            raise ValidationError(
                "This quiz can no longer be edited (it has been submitted, "
                "approved, or published)."
            )

        serializer = BulkQuestionCreateSerializer(
            data=request.data,
            context={"quiz": quiz},
        )
        serializer.is_valid(raise_exception=True)
        created = serializer.save()
        recalc_total_marks(quiz)

        return Response(
            {"detail": f"{len(created)} question(s) added.", "count": len(created)},
            status=status.HTTP_201_CREATED,
        )

    def put(self, request, pk):
        """
        PUT /teacher/quizzes/:pk/questions/bulk/

        Replace-semantics sibling of the POST above, for the builder's
        "save": { "questions": [{id?, text, marks, order, explanation,
        topic, difficulty, source, section?, suggest_to_bank?,
        choices:[{text,is_correct}]}, ...] }.

        `section` and `suggest_to_bank` are applied ONLY when the key is
        present — an older client that omits them must not have its grouping
        stripped or its bank opt-in reset.
        Questions with an `id` already on this quiz are updated in place
        (choices fully replaced); questions without `id` are created;
        existing questions whose `id` is absent from the payload are
        deleted. All-or-nothing in one transaction.
        """
        require_teacher_context(request)

        quiz = get_object_or_404(Quiz, pk=pk)

        if quiz.created_by != request.user:
            raise PermissionDenied("Not authorized for this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        if not quiz.is_editable:
            raise ValidationError(
                "This quiz can no longer be edited (it has been submitted, "
                "approved, or published)."
            )

        payload = request.data.get("questions", [])
        if not isinstance(payload, list):
            raise ValidationError("`questions` must be a list.")

        existing_by_id = {str(q.id): q for q in quiz.questions.all()}
        valid_sources = {c[0] for c in Question.SOURCE_CHOICES}
        section_ids = {str(s.id) for s in quiz.sections.all()}
        keep_ids = set()
        cleaned = []

        for i, q_data in enumerate(payload):
            choices = q_data.get("choices", [])
            if len(choices) < 2:
                raise ValidationError(f"Question {i + 1}: at least two choices required.")
            if sum(1 for c in choices if c.get("is_correct")) != 1:
                raise ValidationError(f"Question {i + 1}: exactly one correct answer required.")
            if not q_data.get("text", "").strip():
                raise ValidationError(f"Question {i + 1}: text is required.")
            if not q_data.get("explanation", "").strip():
                raise ValidationError(f"Question {i + 1}: explanation is required.")

            q_id = str(q_data["id"]) if q_data.get("id") else None
            if q_id and q_id not in existing_by_id:
                raise ValidationError(f"Question {i + 1}: not part of this quiz.")

            # `section` is applied ONLY when the key is present. Defaulting a
            # missing key to None would re-run the section-orphaning bug from
            # the other side: the pre-Phase-5 builder doesn't send `section`,
            # so every save would silently strip the grouping off a sectioned
            # mock paper. Send `"section": null` to deliberately ungroup one.
            section_given = "section" in q_data
            section_id = q_data.get("section")
            if section_given and section_id is not None:
                section_id = str(section_id)
                if section_id not in section_ids:
                    raise ValidationError(
                        f"Question {i + 1}: section is not a section of this quiz."
                    )

            # Same present-vs-absent rule as `section`, and for the same
            # reason: a client that doesn't send the key must not have its
            # questions silently re-flagged. Absent means "leave it alone".
            suggest_given = "suggest_to_bank" in q_data

            cleaned.append({
                "id": q_id,
                **({"section_id": section_id} if section_given else {}),
                **({"suggest_to_bank": bool(q_data.get("suggest_to_bank"))}
                   if suggest_given else {}),
                "text": q_data["text"].strip(),
                "marks": int(q_data.get("marks") or 1),
                "order": q_data.get("order", i),
                "explanation": q_data.get("explanation", "").strip(),
                "topic": q_data.get("topic", "") or "",
                "difficulty": q_data.get("difficulty") or Question.DIFFICULTY_MEDIUM,
                "source": q_data.get("source") if q_data.get("source") in valid_sources else Question.SOURCE_MANUAL,
                "choices": [
                    {"text": c.get("text", "").strip(), "is_correct": bool(c.get("is_correct")),
                     **({"id": str(c["id"])} if c.get("id") else {})}
                    for c in choices if c.get("text", "").strip()
                ],
            })
            if q_id:
                keep_ids.add(q_id)

        profile = getattr(request.user, "teacher_profile", None)
        auto_suggest = True if profile is None else profile.auto_suggest_questions

        # ── Once anyone has answered, the paper's STRUCTURE is frozen ────
        # StudentAnswer.selected_choice and .question are CASCADE, and this
        # save used to delete-and-recreate every question's choices — so a
        # teacher fixing a typo on a live quiz silently erased every
        # learner's answers while their scores stayed, and every review then
        # showed all questions as skipped. With answers on record a save may
        # still fix WORDING (question, choice text, explanation, topic,
        # difficulty, section), matched by choice id and updated in place.
        # It may not add or remove questions or choices, move the correct
        # answer, or change marks: each of those would re-grade or orphan
        # what people already answered. Duplicate the quiz to change those.
        answered = StudentAnswer.objects.filter(question__quiz=quiz).exists()
        if answered:
            _assert_structure_unchanged(cleaned, existing_by_id, payload)

        with transaction.atomic():
            if answered:
                for q_data in cleaned:
                    choices_data = q_data.pop("choices")
                    question = existing_by_id[q_data.pop("id")]
                    for field, value in q_data.items():
                        setattr(question, field, value)
                    question.save()
                    by_id = {str(c.id): c for c in question.choices.all()}
                    for c in choices_data:
                        choice = by_id[str(c["id"])]
                        if choice.text != c["text"]:
                            choice.text = c["text"]
                            choice.save(update_fields=["text"])
                recalc_total_marks(quiz)
                return Response(
                    {"detail": f"{len(cleaned)} question(s) saved.",
                     "count": len(cleaned), "structure_locked": True},
                    status=status.HTTP_200_OK,
                )

            quiz.questions.exclude(id__in=keep_ids).delete()

            for q_data in cleaned:
                choices_data = q_data.pop("choices")
                q_id = q_data.pop("id")
                if q_id:
                    # setattr + save(), NOT queryset.update(): .update() goes
                    # straight to SQL and never runs Question.save(), so the
                    # `suggest_to_bank=False ⟹ bank_state="private"` invariant
                    # was silently skipped on every builder save. Harmless
                    # while this endpoint ignored suggest_to_bank; the moment
                    # it accepts one (above), a teacher turning the switch off
                    # would have left bank_state="suggested" and the question
                    # sitting in the admin's curation queue anyway.
                    question = existing_by_id[q_id]
                    for field, value in q_data.items():
                        setattr(question, field, value)
                    question.save()
                    question.choices.all().delete()
                else:
                    # A brand-new question inherits the teacher's auto-suggest
                    # default when the client didn't state one. Existing rows
                    # are untouched — the preference is a default for new work,
                    # never a retroactive sweep over an admin's decisions.
                    q_data.setdefault("suggest_to_bank", auto_suggest)
                    question = Question.objects.create(quiz=quiz, **q_data)
                Choice.objects.bulk_create([
                    Choice(question_id=question.id, text=c["text"],
                           is_correct=c["is_correct"])
                    for c in choices_data
                ])

            # Inside the transaction: the marks total and the questions it is
            # derived from must never be observable out of step.
            recalc_total_marks(quiz)

        return Response(
            {"detail": f"{len(cleaned)} question(s) saved.", "count": len(cleaned)},
            status=status.HTTP_200_OK,
        )


class SubmitQuizForReviewView(APIView):
    """
    PATCH /teacher/quizzes/:pk/publish/
    PATCH /teacher/quizzes/:pk/submit-for-review/  (same behaviour, clearer name)

    Historically this instantly published a quiz. Quizzes now go through
    admin verification first: this moves a DRAFT/REJECTED quiz to PENDING
    review. It only becomes visible to students (is_published=True) once an
    admin approves it — see AdminQuizReviewView.
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(Quiz, pk=pk)

        if quiz.created_by != request.user:
            raise PermissionDenied("Not authorized.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        if not quiz.is_editable:
            if quiz.review_status == Quiz.REVIEW_PENDING:
                raise ValidationError("This quiz is already awaiting admin review.")
            raise ValidationError("This quiz has already been approved and published.")

        if not quiz.questions.exists():
            raise ValidationError("Cannot submit an empty quiz for review.")

        total_marks = quiz.questions.aggregate(
            total=models.Sum("marks")
        )["total"] or 0

        quiz.total_marks = total_marks
        quiz.review_status = Quiz.REVIEW_PENDING
        quiz.submitted_for_review_at = timezone.now()
        # A resubmission after rejection clears the previous note/reviewer.
        quiz.review_note = ""
        quiz.reviewed_by = None
        quiz.reviewed_at = None
        quiz.save(update_fields=[
            "total_marks", "review_status", "submitted_for_review_at",
            "review_note", "reviewed_by", "reviewed_at",
        ])

        return Response(
            {"detail": "Quiz submitted for admin review.", "review_status": quiz.review_status},
            status=status.HTTP_200_OK,
        )


# Backward-compatible alias — some older frontend builds may still call the
# original class name. Both point at the same submit-for-review behaviour.
PublishQuizView = SubmitQuizForReviewView


class TeacherQuizAssignView(APIView):
    """PATCH /teacher/quizzes/:pk/assign/   {assign: bool, batch_ids?: [...]}

    The Phase 1 endpoint: a teacher makes their OWN quiz live for their OWN
    batches, with no admin involvement. Independent of `review_status`, which
    is now purely informational — SubmitQuizForReviewView (publish/ and
    submit-for-review/) is untouched and still only asks an admin to look at
    the questions.

    Writes two things, in an order that matters:

      1. `batches` (M2M) — the whole scope. An EMPTY set means every batch of
         the course, so passing [] deliberately widens a quiz.
      2. `is_assigned` — the gate every student queryset reads.

    Phase 10 removed two mirrors that used to be written here. `is_published`,
    once the teacher UI moved to is_assigned and nothing read it; and the
    `batch` legacy FK, once create and duplicate both populated the M2M so
    quizzes/visibility.py no longer needed a fallback.

    The M2M is written BEFORE the save because activity/signals.py's
    `quiz_published` post_save receiver resolves the notify audience from the
    batch scope. Save first and it would notify the PREVIOUS batches.
    """

    permission_classes = [IsAuthenticated, IsEmailVerified]

    def patch(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(
            Quiz.objects.select_related("subject"), pk=pk,
        )
        if quiz.created_by != request.user:
            raise PermissionDenied("You did not create this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        serializer = QuizAssignSerializer(
            data=request.data, context={"quiz": quiz, "request": request},
        )
        serializer.is_valid(raise_exception=True)
        assign = serializer.validated_data["assign"]
        # Absent (vs []) means "don't touch the scope" — see the serializer's
        # docstring for why that distinction is essential.
        batches = serializer.validated_data.get("batch_ids")

        with transaction.atomic():
            if batches is not None:
                # The M2M is the whole scope now — Phase 10 dropped the
                # `batch` shim this used to mirror into.
                quiz.batches.set(batches)

            # Backstop: whatever route a quiz took to get here, it must not go
            # live with a zero denominator — that is what silently blanks every
            # student's score percentage.
            recalc_total_marks(quiz)

            quiz.is_assigned = assign
            quiz.save(update_fields=["is_assigned", "updated_at"])

        return Response(
            QuizDetailTeacherSerializer(quiz, context={"request": request}).data
        )


class TeacherQuizSectionsView(APIView):
    """PUT /teacher/quizzes/:pk/sections/   {sections: [{id?, name, order?,
    instructions?}, ...]}

    Replaces the quiz's section set and returns the result. Owner-only, same
    gate as TeacherQuizAssignView (created_by == request.user, after
    require_teacher_context).

    ── REPLACE SEMANTICS, and why this is not "delete all, recreate" ───────
    The obvious implementation — `quiz.sections.all().delete()` then create
    everything from the payload — is silently destructive. Question.section
    is SET_NULL, so deleting a section NULLs the section FK of every question
    in it. A teacher who opened the builder, renamed "Section A" to
    "Section A · Objective" and hit save would get back a paper whose
    sections exist but are all empty: every question flattened into the
    unsectioned list, no error, nothing to undo. The rename is the single
    most common edit, so that bug would be near-universal.

    So sections are matched BY ID:

      · payload entry WITH an id that belongs to this quiz → updated in
        place. The row survives, so `question.section_id` still points at it
        and the grouping is untouched.
      · payload entry with NO id → created.
      · existing section whose id is absent from the payload → deleted, and
        SET_NULL merges its questions back into the flat list. That is the
        intended "ungroup this section" behaviour, and it is the ONLY case
        that should move any question.
      · id that isn't one of this quiz's sections → 400, not a silent
        create. It means the client is confused about which quiz it is
        editing, and inventing a section would hide that.

    Deliberately NOT gated on `quiz.is_editable` (unlike AddQuestionView):
    is_editable tracks the admin review workflow, which Phase 1 severed from
    the teacher's own control of their own quiz. Sections are structure, not
    question content, and a teacher must be able to fix a section title on a
    live paper without asking an admin.
    """

    permission_classes = [IsAuthenticated, IsEmailVerified]

    def put(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(Quiz.objects.select_related("subject"), pk=pk)
        if quiz.created_by != request.user:
            raise PermissionDenied("You did not create this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        payload = request.data.get("sections", [])
        if not isinstance(payload, list):
            raise ValidationError("`sections` must be a list.")

        existing = {str(s.id): s for s in quiz.sections.all()}
        seen_ids = set()
        cleaned = []

        for i, row in enumerate(payload):
            if not isinstance(row, dict):
                raise ValidationError(f"Section {i + 1}: expected an object.")
            name = (row.get("name") or "").strip()
            if not name:
                raise ValidationError(f"Section {i + 1}: name is required.")
            if len(name) > 80:
                raise ValidationError(
                    f"Section {i + 1}: name is longer than 80 characters."
                )

            sid = str(row["id"]) if row.get("id") else None
            if sid is not None:
                if sid not in existing:
                    raise ValidationError(
                        f"Section {i + 1}: not a section of this quiz."
                    )
                if sid in seen_ids:
                    raise ValidationError(
                        f"Section {i + 1}: id repeated in the payload."
                    )
                seen_ids.add(sid)

            # order defaults to the payload position, so a client that just
            # sends the list in the right order gets the right order.
            try:
                order = int(row["order"]) if row.get("order") is not None else i
            except (TypeError, ValueError):
                raise ValidationError(f"Section {i + 1}: order must be a number.")
            if order < 0:
                raise ValidationError(f"Section {i + 1}: order must not be negative.")

            cleaned.append({
                "id": sid,
                "name": name,
                "order": order,
                "instructions": (row.get("instructions") or "").strip(),
            })

        with transaction.atomic():
            # Only genuinely removed sections are deleted — see the docstring.
            quiz.sections.exclude(id__in=seen_ids).delete()

            for row in cleaned:
                sid = row.pop("id")
                if sid:
                    QuizSection.objects.filter(id=sid).update(**row)
                else:
                    QuizSection.objects.create(quiz=quiz, **row)

        return Response(
            QuizSectionSerializer(
                quiz.sections.all(), many=True, context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )


class TeacherDeleteQuizView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def delete(self, request, pk):
        quiz = get_object_or_404(
            Quiz.objects.select_related("subject"),
            pk=pk
        )

        require_teacher_context(request)

        if quiz.created_by != request.user:
            raise PermissionDenied("You did not create this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        attempt_count = quiz.attempts.count()

        # If students can see it and it has attempts, require explicit
        # confirmation via ?force=true.
        #
        # is_assigned, NOT the retiring is_published mirror — this is the
        # guard that stops a teacher destroying real attempts by accident, so
        # reading a field that is about to disappear (and would then be False
        # for every quiz) would quietly remove the confirmation entirely.
        # Gated on attempts ALONE. It used to also require `is_assigned`, so
        # unassigning a quiz first turned this into a plain delete that took
        # every attempt and score with it behind no confirmation at all.
        if attempt_count > 0:
            force = request.query_params.get("force", "").lower() == "true"
            if not force:
                return Response(
                    {
                        "detail": f"This quiz has {attempt_count} student attempt(s). "
                        f"Deleting will permanently remove all attempts and scores. "
                        f"Pass ?force=true to confirm.",
                        "attempt_count": attempt_count,
                        "requires_force": True,
                    },
                    status=status.HTTP_409_CONFLICT
                )

        quiz.delete()

        return Response(
            {"detail": "Quiz deleted successfully."},
            status=status.HTTP_204_NO_CONTENT
        )


class TeacherQuizDuplicateView(APIView):
    """
    POST /teacher/quizzes/:pk/duplicate/

    Deep-copies a quiz (any review_status) into a fresh, unpublished draft
    owned by the same teacher — questions and choices included, attempts
    and review history left behind.
    """
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(
            Quiz.objects.prefetch_related("questions__choices"), pk=pk
        )

        if quiz.created_by != request.user:
            raise PermissionDenied("Not authorized for this quiz.")
        # Ownership alone is a standing grant (CLAUDE.md, academy rule 11):
        # a teacher whose assignment ended could still edit, assign and
        # delete live quizzes. Owning AND still teaching the subject.
        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("You no longer teach this subject.")

        new_quiz = Quiz.objects.create(
            subject=quiz.subject,
            created_by=request.user,
            title=f"{quiz.title} (copy)",
            description=quiz.description,
            time_limit_minutes=quiz.time_limit_minutes,
            quiz_type=quiz.quiz_type,
            chapter_note=quiz.chapter_note,
            no_specific_chapter=quiz.no_specific_chapter,
        )

        # Copy the REAL delivery scope, not just the legacy single-batch FK.
        #
        # This only copied `batch`, so duplicating a multi-batch quiz produced
        # a copy with an empty `batches` set. quizzes/visibility.py reads empty
        # as "every batch of the course" and is currently saved only by its
        # fallback to the legacy FK — so the copy silently narrowed to one
        # batch, and would LEAK to every batch of the course the moment that
        # FK is retired. Copying the M2M is what makes dropping it safe.
        new_quiz.batches.set(quiz.batches.all())

        # Curriculum placement. Copied neither before, so a duplicate lost its
        # chapter outright — invisible, because the builder simply showed no
        # chapter selected. Tags are the only representation since Phase 10.
        tags = tags_for(quiz)
        if tags:
            set_tags(new_quiz, [(t.chapter, t.custom_label, t.order) for t in tags])

        for q in quiz.questions.all():
            new_q = Question.objects.create(
                quiz=new_quiz,
                text=q.text,
                marks=q.marks,
                order=q.order,
                explanation=q.explanation,
                topic=q.topic,
                difficulty=q.difficulty,
                source=q.source,
            )
            Choice.objects.bulk_create([
                Choice(question=new_q, text=c.text, is_correct=c.is_correct)
                for c in q.choices.all()
            ])

        return Response(
            {"id": new_quiz.id, "detail": "Quiz duplicated as a new draft."},
            status=status.HTTP_201_CREATED,
        )


class TeacherQuizStatsView(APIView):
    """
    GET /teacher/quizzes/stats/

    The two numbers T1's stat strip cannot derive from the quiz list itself:
    how many attempts this teacher's quizzes took this week, and the same for
    the week before, so the card can show a real delta rather than a decorative
    one.

    "This week" is the trailing 7 days, not a calendar week — a Monday-anchored
    window would show a near-empty card every Monday morning, which reads as a
    collapse in usage rather than as the week having just started.

    The bank counts on the other two cards come from
    /teacher/question-bank/summary/, and the live count is derived client-side
    from the quiz list (which is unpaginated, so that count is complete).
    """
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]

    def get(self, request):
        now = timezone.now()
        week_ago = now - timedelta(days=7)
        two_weeks_ago = now - timedelta(days=14)

        mine = QuizAttempt.objects.filter(
            quiz__created_by=request.user,
            status=QuizAttempt.STATUS_SUBMITTED,
        )
        this_week = mine.filter(submitted_at__gte=week_ago).count()
        last_week = mine.filter(
            submitted_at__gte=two_weeks_ago, submitted_at__lt=week_ago,
        ).count()

        return Response({
            "attempts_this_week": this_week,
            "attempts_last_week": last_week,
            "attempts_delta": this_week - last_week,
        })


def _t1_row_annotations():
    """The extra per-quiz counts T1's rows need (Phase 6).

    Each bank count is filtered on `bank_state`, and every one of them is
    `distinct=True` — without it, joining questions and attempts in the same
    queryset multiplies each question row by that quiz's attempt count and the
    chips read wildly high on any quiz anyone has actually sat.
    """
    def bank(state):
        return Count("questions", filter=Q(questions__bank_state=state), distinct=True)

    return {
        "batch_count": Count("batches", distinct=True),
        "bank_accepted": bank(Question.BANK_STATE_ACCEPTED),
        "bank_suggested": bank(Question.BANK_STATE_SUGGESTED),
        "bank_changes_requested": bank(Question.BANK_STATE_CHANGES_REQUESTED),
        "bank_private": bank(Question.BANK_STATE_PRIVATE),
    }


class TeacherAllQuizListView(generics.ListAPIView):
    """Every quiz across every subject this teacher is assigned to.

    The faculty Quizzes screen is one flat, subject-filtered list (design
    handoff screen 12). Before this existed the frontend called
    TeacherSubjectQuizListView once per subject and flattened client-side.

    NOTE the difference from the per-subject view: that one can compute the
    enrolled-student count ONCE as a scalar, because every quiz it returns
    belongs to the same course. Across subjects the denominator varies per row,
    so submission_rate needs a correlated subquery on each quiz's own course —
    reusing the scalar here would have divided every subject's attempts by one
    arbitrary course's enrolment.
    """

    serializer_class = TeacherQuizAnalyticsSerializer
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]

    def get_queryset(self):
        from enrollments.models import Enrollment

        enrolled_per_course = (
            Enrollment.objects
            .filter(course_id=OuterRef("subject__course_id"), status="ACTIVE")
            .values("course_id")
            .annotate(n=Count("id"))
            .values("n")[:1]
        )

        return (
            Quiz.objects
            .filter(
                subject__teaching_assignments__teacher=self.request.user,
                subject__teaching_assignments__is_active=True,
            )
            .select_related("subject", "subject__course__board")
            .annotate(
                enrolled_count=Coalesce(
                    Subquery(enrolled_per_course, output_field=IntegerField()),
                    Value(0),
                ),
                total_attempts=Count("attempts", filter=_SUBMITTED_ATTEMPTS, distinct=True),
                average_score=Avg("attempts__score", filter=_SUBMITTED_ATTEMPTS),
                highest_score=Max("attempts__score", filter=_SUBMITTED_ATTEMPTS),
                lowest_score=Min("attempts__score", filter=_SUBMITTED_ATTEMPTS),
                questions_count=Count("questions", distinct=True),
                # DISTINCT LEARNERS, not attempts. submission_rate used to
                # divide the raw attempt count by the enrolment, so one
                # student retaking 15 times in a class of 10 read "150%
                # submitted". Counting learner_profile skips legacy
                # (pre-profile) attempts where it is NULL — those under-count
                # rather than over-count, which is the safe direction here.
                submitted_learners=Count(
                    "attempts__learner_profile",
                    filter=_SUBMITTED_ATTEMPTS,
                    distinct=True,
                ),
            )
            .annotate(
                submission_rate=Case(
                    When(
                        enrolled_count__gt=0,
                        then=F("submitted_learners") * 100.0 / F("enrolled_count"),
                    ),
                    default=Value(0.0),
                    output_field=FloatField(),
                )
            )
            # distinct(): a teacher listed twice on one subject would otherwise
            # duplicate every quiz on it.
            .annotate(**_t1_row_annotations())
            .distinct()
            .order_by("-created_at")
        )

    def list(self, request, *args, **kwargs):
        # attach_chapter_tags is two queries for the whole page instead of one
        # per row — ContentChapterTag is a generic relation, so plain
        # prefetch_related() can't reach it without a GenericRelation on Quiz.
        queryset = self.filter_queryset(self.get_queryset())
        rows = attach_chapter_tags(list(queryset))
        return Response(self.get_serializer(rows, many=True).data)


class TeacherSubjectQuizListView(generics.ListAPIView):
    serializer_class = TeacherQuizAnalyticsSerializer
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]

    def get_queryset(self):
        user = self.request.user
        subject_id = self.kwargs["subject_id"]

        subject = get_object_or_404(
            Subject.objects.select_related("course"),
            id=subject_id
        )

        if not teaches_subject(user, subject):
            raise PermissionDenied("Not assigned to this subject.")

        enrolled_count_subquery = (
            subject.course.enrollments.filter(status="ACTIVE").count()
        )

        return (
            Quiz.objects
            .filter(subject=subject)
            .select_related("subject", "subject__course__board")
            # Same SUBMITTED-only / distinct-learner rules as
            # TeacherAllQuizListView above — the two endpoints feed the same
            # card, so they must not disagree.
            .annotate(
                total_attempts=Count("attempts", filter=_SUBMITTED_ATTEMPTS, distinct=True),
                average_score=Avg("attempts__score", filter=_SUBMITTED_ATTEMPTS),
                highest_score=Max("attempts__score", filter=_SUBMITTED_ATTEMPTS),
                lowest_score=Min("attempts__score", filter=_SUBMITTED_ATTEMPTS),
                questions_count=Count("questions", distinct=True),
                submission_rate=Count(
                    "attempts__learner_profile",
                    filter=_SUBMITTED_ATTEMPTS,
                    distinct=True,
                ) * 100.0 / (enrolled_count_subquery or 1),
                # batch_count and the bank chips were annotated ONLY on
                # TeacherAllQuizListView. The serializer defaults batch_count
                # to 0, and the frontend reads 0 as "no batches scoped" =
                # "Live for all batches" — so every batch-scoped quiz claimed
                # course-wide visibility on this endpoint, which the list
                # screen falls back to when /teacher/quizzes/all/ 404s.
                # A wrong visibility claim is worse than a missing one.
                **_t1_row_annotations(),
            )
            .order_by("-created_at")
        )


# =====================================================
# STUDENT VIEWS
# =====================================================

class StudentDashboardView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request):
        status_filter = request.query_params.get("status")
        subject_id = request.query_params.get("subject")
        course_id = request.query_params.get("course")

        user = request.user

        # Everything on this dashboard is per LEARNER PROFILE: which courses
        # are unlocked, which quizzes were attempted, and the scores shown.
        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                status=403,
            )

        from django.utils import timezone as _tz
        from enrollments.models import Subscription as _Sub

        quizzes = (
            Quiz.objects
            .filter(
                subject__course__subscriptions__learner_profile=learner,
                subject__course__subscriptions__status=_Sub.STATUS_ACTIVE,
                subject__course__subscriptions__expires_at__gt=_tz.now(),
                is_assigned=True,
            )
            .distinct()
            .select_related("subject", "subject__course__board", "created_by")
            .annotate(questions_count=Count("questions", distinct=True))
            .prefetch_related(
                Prefetch(
                    "attempts",
                    queryset=QuizAttempt.objects.filter(
                        learner_profile=learner
                    ).order_by("-attempt_number"),
                    to_attr="user_attempts",
                ),
                Prefetch(
                    "attempts",
                    # Only attempts with at least one answer count as a real
                    # completion. A 0-answer SUBMITTED row (auto-closed on
                    # timer expiry, or an empty grace-window auto-submit)
                    # must NOT flip the quiz to "completed" — that is exactly
                    # what locked students out of quizzes they never answered.
                    queryset=QuizAttempt.objects.filter(
                        learner_profile=learner,
                        status=QuizAttempt.STATUS_SUBMITTED,
                    ).annotate(_answer_count=Count("answers"))
                    .filter(_answer_count__gt=0)
                    .order_by("-attempt_number"),
                    to_attr="user_submitted_attempts",
                ),
            )
            .distinct()
        )

        # Course scoping. A learner profile can hold live subscriptions to
        # several courses at once (Class 7 + Class 10 + Class 12), and the
        # subscription join above spans ALL of them — so without this the
        # Hub showed another class's quizzes under the active course, which
        # is exactly what was reported. Assignments/materials avoid this by
        # taking the course id as a URL kwarg; quizzes is a flat endpoint,
        # so it takes it as a query param instead. Still optional, for any
        # caller that genuinely wants the whole profile (e.g. a future
        # cross-course "everything" view).
        if course_id:
            quizzes = quizzes.filter(subject__course_id=course_id)

        # Batch isolation, finally enforced — see the warning on Quiz.batch.
        # Course-wide quizzes plus this learner's own batch's quizzes,
        # matching materials/views.py's StudentCourseMaterials exactly.
        #
        # This is applied UNCONDITIONALLY. It used to live inside the
        # `if course_id:` above, on the reasoning that a batch belongs to one
        # course so batch scoping was only meaningful with a course in scope.
        # That was true when written — Quiz.batch was declared but unused, so
        # every quiz was course-wide and the gap had no victims — and it went
        # stale the moment quizzes started carrying real batches (batch_id is
        # required by QuizCreateSerializer and lands in the `batches` M2M).
        # By then `GET /api/student/quizzes/` with no ?course= was returning
        # every batch's quizzes, in every subscribed course, to anyone.
        # Reproduced live before this fix; see
        # QuizNoCourseParamBatchScopingTest.
        #
        # Making ?course= required would also have closed it, and the only
        # live caller (QuizHub.jsx) always sends it — but this is public API
        # surface, and 400-ing an unknown consumer is a worse outcome than
        # answering it correctly.
        #
        # Either branch fails CLOSED to course-wide-only when the learner has
        # no batch for a course, so the two agree on any course they both
        # cover. Both rules are Exists()-based: no join, so no duplicate rows
        # into the questions_count Count() annotated above, and none from the
        # one-term-per-course OR the multi-course branch builds. See
        # quizzes/visibility.py.
        if course_id:
            quizzes = quizzes.filter(batch_scope_q(active_batch_id(
                learner_profile=learner,
                course_id=course_id,
            )))
        else:
            quizzes = quizzes.filter(batch_scope_q_across_courses(
                active_batch_ids(learner_profile=learner)
            ))

        if subject_id:
            quizzes = quizzes.filter(subject_id=subject_id)

        # Mirrors the prefetch above: a quiz only counts as "completed" once
        # the profile has a SUBMITTED attempt that actually holds answers, so
        # a 0-answer ghost row can never mark it done / send the student to
        # review.
        submitted_ids = set(
            QuizAttempt.objects.filter(
                learner_profile=learner,
                status=QuizAttempt.STATUS_SUBMITTED,
            ).annotate(_answer_count=Count("answers"))
            .filter(_answer_count__gt=0)
            .values_list("quiz_id", flat=True).distinct()
        )

        if status_filter == "completed":
            quizzes = quizzes.filter(id__in=submitted_ids)
        elif status_filter == "pending":
            quizzes = quizzes.exclude(id__in=submitted_ids)

        serializer = QuizDashboardSerializer(
            quizzes,
            many=True,
            context={"request": request, "submitted_ids": submitted_ids},
        )

        return Response(serializer.data)


class StudentPracticeChaptersView(APIView):
    """
    GET /student/practice/chapters/?subject=<id>

    S1's "Practise by chapter" card: every chapter of the learner's subjects
    that has questions available in the shared ShikshaCom bank, with how the
    learner has actually done on it.

    `accuracy` is computed ONLY from graded attempts on real teacher tests —
    practice is explicitly excluded (Phase 8 item 4). Practising a weak
    chapter must not flatter the number that told you it was weak, or the
    weak-area report becomes a mirror of how much you practised rather than
    what you know.

    `available` counts bank questions the learner could be served. A chapter
    with none is returned with available=0 rather than hidden, so the list
    reflects the syllabus rather than silently shrinking.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request):
        from courses.models import Chapter
        from enrollments.models import Enrollment

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.",
                 "lock_reason": "no_learner_profile"},
                status=403,
            )

        course_ids = (
            Enrollment.objects
            .filter(learner_profile=learner, status=Enrollment.STATUS_ACTIVE)
            .values_list("course_id", flat=True)
        )
        chapters = Chapter.objects.filter(subject__course_id__in=course_ids)
        subject_id = request.query_params.get("subject")
        if subject_id:
            chapters = chapters.filter(subject_id=subject_id)
        chapters = chapters.select_related("subject").order_by(
            "subject__name", "order", "title")

        # How many accepted bank questions exist per chapter, in one query.
        #
        # Grouped on the CHAPTER TAG rather than the legacy `quiz__chapter` FK
        # (Phase 10 retires that FK; migration 0028 + QuizCreateSerializer's
        # mirror guarantee every chaptered quiz has a matching tag, so this
        # sees everything the FK did). Reaching the tag as a join needs the
        # GenericRelation declared on Quiz.
        #
        # A quiz tagged to several chapters contributes its questions to EACH
        # of them, which is what tagging a question set to two chapters means.
        # That is a group-by over the join, so no row is double-counted WITHIN
        # a chapter — the inflation trap only bites an ungrouped aggregate.
        bank_rows = (
            Question.objects
            .filter(
                bank_state=Question.BANK_STATE_ACCEPTED,
                quiz__chapter_tags__chapter__in=chapters,
            )
            .values("quiz__chapter_tags__chapter")
            .annotate(n=Count("id", distinct=True))
        )
        available = {r["quiz__chapter_tags__chapter"]: r["n"] for r in bank_rows}

        # Graded accuracy per chapter. Practice sets carry no chapter FK of
        # their own and are excluded by quiz_type anyway — stated explicitly
        # here so a future practice implementation cannot leak in silently.
        graded = (
            StudentAnswer.objects
            .filter(
                attempt__learner_profile=learner,
                attempt__status=QuizAttempt.STATUS_SUBMITTED,
                question__quiz__chapter_tags__chapter__in=chapters,
            )
            .exclude(question__quiz__quiz_type=Quiz.TYPE_PRACTICE)
            .values("question__quiz__chapter_tags__chapter")
            .annotate(
                total=Count("id", distinct=True),
                right=Count("id", filter=Q(is_correct=True), distinct=True),
            )
        )
        by_chapter = {
            g["question__quiz__chapter_tags__chapter"]: (g["total"], g["right"])
            for g in graded
        }

        out = []
        for ch in chapters:
            total, right = by_chapter.get(ch.id, (0, 0))
            out.append({
                "chapter_id": str(ch.id),
                "title": ch.title,
                "subject_id": str(ch.subject_id),
                "subject_name": ch.subject.name,
                "is_custom": ch.is_custom,
                "available": available.get(ch.id, 0),
                "answered": total,
                # None, not 0 — "never tried" and "got everything wrong" are
                # different things, and the UI tints them differently.
                "accuracy": None if total == 0 else round(right * 100.0 / total),
            })
        return Response(out)


class StudentPracticeStartView(APIView):
    """
    POST /student/practice/start/   { chapter_id, count? }

    Draws a fresh practice set for one chapter from the shared ShikshaCom
    bank — accepted questions only, so a learner never practises against
    something an admin has not vetted or a teacher kept private.

    Every start re-draws. That is the spec's rule ("retry re-draws a fresh
    sample from the site bank") and it is also what keeps the weak-area
    report meaningful: re-answering one memorised set would raise the
    accuracy number without the learner knowing any more than before.

    Ungraded by construction — see PracticeSession's docstring. Nothing here
    writes a QuizAttempt, so no score, no attempt quota, and no path by which
    this can reach graded analytics.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def post(self, request):
        from courses.models import Chapter
        from enrollments.models import Enrollment

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.",
                 "lock_reason": "no_learner_profile"},
                status=403,
            )

        chapter_id = request.data.get("chapter_id")
        if not chapter_id:
            raise ValidationError({"chapter_id": "Required."})

        chapter = get_object_or_404(
            Chapter.objects.select_related("subject"), id=chapter_id)

        # Same gate as every other student read: you can only practise a
        # chapter of a course you are actually enrolled in.
        enrolled = Enrollment.objects.filter(
            learner_profile=learner,
            course_id=chapter.subject.course_id,
            status=Enrollment.STATUS_ACTIVE,
        ).exists()
        if not enrolled:
            raise PermissionDenied("You are not enrolled in this course.")

        try:
            count = min(int(request.data.get("count") or 10), 30)
        except (TypeError, ValueError):
            count = 10

        # Chapter TAG, not the legacy FK — same source the supply count above
        # uses, so "N questions available" and what actually gets served can
        # never disagree. distinct() because a quiz tagged to this chapter more
        # than once (or joined via several tag rows) would otherwise repeat its
        # questions in the pool and skew the random sample toward them.
        pool = list(
            Question.objects
            .filter(
                bank_state=Question.BANK_STATE_ACCEPTED,
                quiz__chapter_tags__chapter=chapter,
            )
            .prefetch_related("choices")
            .distinct()
        )
        if not pool:
            return Response(
                {"detail": "No questions in the ShikshaCom bank for this chapter yet.",
                 "available": 0},
                status=status.HTTP_409_CONFLICT,
            )

        import random
        picked = random.sample(pool, min(count, len(pool)))

        session = PracticeSession.objects.create(
            learner_profile=learner, chapter=chapter)
        session.questions.set(picked)

        return Response({
            "session_id": str(session.id),
            "chapter_id": str(chapter.id),
            "chapter_title": chapter.title,
            "questions": [
                {
                    "id": str(q.id),
                    "text": q.text,
                    "marks": q.marks,
                    "difficulty": q.difficulty,
                    # The answer key never leaves the server on a start call —
                    # same discipline the mock attempt uses.
                    "choices": [
                        {"id": str(c.id), "text": c.text}
                        for c in q.choices.all()
                    ],
                }
                for q in picked
            ],
        }, status=status.HTTP_201_CREATED)


class StudentPracticeAnswerView(APIView):
    """
    POST /student/practice/<session_id>/answer/   { question_id, choice_id }

    Records one practice answer and returns the verdict immediately, because
    that is what practice IS: "answer shown after each question" (README §T2's
    practice card). A mock withholds the key until submit; practice would be
    pointless if it did the same.

    Re-answering a question inside the same session is refused rather than
    overwritten. Retrying draws a fresh session (see StudentPracticeStartView),
    so the record of what a learner knew at a point in time stays intact —
    overwriting would let a second guess rewrite the first, which is the same
    self-flattering loop that keeping practice out of graded analytics exists
    to prevent.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def post(self, request, pk):
        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.",
                 "lock_reason": "no_learner_profile"},
                status=403,
            )

        session = get_object_or_404(PracticeSession, pk=pk)
        if session.learner_profile_id != learner.id:
            raise PermissionDenied("Not your practice session.")

        question_id = request.data.get("question_id")
        choice_id = request.data.get("choice_id")
        if not question_id or not choice_id:
            raise ValidationError(
                {"detail": "question_id and choice_id are both required."})

        # The question must be one this session actually served — otherwise a
        # learner could answer any question in the bank and shape their own
        # weak-area picture.
        question = session.questions.filter(id=question_id).first()
        if question is None:
            raise ValidationError(
                {"question_id": "Not part of this practice set."})

        choice = Choice.objects.filter(id=choice_id, question=question).first()
        if choice is None:
            raise ValidationError({"choice_id": "Not a choice of that question."})

        if PracticeAnswer.objects.filter(
                session=session, question=question).exists():
            raise ValidationError(
                {"detail": "Already answered. Start a new practice set to retry."})

        PracticeAnswer.objects.create(
            session=session, question=question,
            selected_choice=choice, is_correct=choice.is_correct,
        )

        answered = session.answers.count()
        total = session.questions.count()
        if answered >= total and session.completed_at is None:
            session.completed_at = timezone.now()
            session.save(update_fields=["completed_at"])

        correct = question.choices.filter(is_correct=True).first()
        return Response({
            "is_correct": choice.is_correct,
            "correct_choice_id": str(correct.id) if correct else None,
            "explanation": question.explanation,
            "answered": answered,
            "total": total,
            "completed": session.completed_at is not None,
        })


class StudentQuizStatsView(APIView):
    """
    GET /student/quizzes/stats/?course=<id>&subject=<id>

    Stat strip for the Hub, scoped to the active learner profile (and
    optionally one course and/or subject): practice streak, average mock
    score, questions solved this week, weakest topic. Without ?course= the
    numbers are profile-wide across every subscribed course, which made the
    strip read identically no matter which class the learner had selected —
    the Hub always sends it. StudentAnswer has no timestamp of its
    own, so "this week"/streak use the parent attempt's started_at as a
    proxy for when the answering happened — fine for a rollup stat, not
    used anywhere scores are computed.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request):
        from datetime import timedelta
        from django.db.models.functions import TruncDate

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                status=403,
            )
        subject_id = request.query_params.get("subject")
        course_id = request.query_params.get("course")

        attempts_qs = QuizAttempt.objects.filter(learner_profile=learner)
        if course_id:
            attempts_qs = attempts_qs.filter(quiz__subject__course_id=course_id)
        if subject_id:
            attempts_qs = attempts_qs.filter(quiz__subject_id=subject_id)

        # ── streak: consecutive days with activity, counting back from today
        # (or from yesterday if nothing has happened yet today) ──────────────
        activity_dates = set(
            attempts_qs.annotate(day=TruncDate("started_at")).values_list("day", flat=True)
        )
        today = timezone.localdate()
        cursor = today if today in activity_dates else today - timedelta(days=1)
        streak_days = 0
        while cursor in activity_dates:
            streak_days += 1
            cursor -= timedelta(days=1)

        # ── average mock score: best % per mock quiz, averaged ──────────────
        mock_attempts = (
            attempts_qs
            .filter(status=QuizAttempt.STATUS_SUBMITTED, quiz__quiz_type=Quiz.TYPE_MOCK)
            .select_related("quiz")
        )
        best_by_quiz = {}
        for a in mock_attempts:
            if not a.quiz.total_marks:
                continue
            # Clamped on the upper end for the same reason as
            # QuizDashboardSerializer.get_best_score — total_marks can fall
            # out of sync with a quiz's questions. NOT clamped on the lower
            # end: negative marking means pct can legitimately be negative,
            # and defaulting the "no entry yet" case to 0 (instead of -inf)
            # used to silently floor a quiz whose every attempt was negative
            # at 0 — max(pct, 0) always won against a first, negative pct.
            pct = min(100.0, a.score * 100.0 / a.quiz.total_marks)
            best_by_quiz[a.quiz_id] = max(
                pct, best_by_quiz.get(a.quiz_id, float("-inf"))
            )
        avg_mock_score = round(sum(best_by_quiz.values()) / len(best_by_quiz), 1) if best_by_quiz else 0

        # ── questions solved this week ───────────────────────────────────────
        week_ago = timezone.now() - timedelta(days=7)
        # Course-scoped for the same reason attempts_qs is: this queryset
        # feeds BOTH questions_solved and weakest_topic, so leaving it
        # profile-wide keeps two of the four stat cards reading identically
        # no matter which class is selected.
        all_answers = StudentAnswer.objects.filter(attempt__learner_profile=learner)
        if course_id:
            all_answers = all_answers.filter(question__quiz__subject__course_id=course_id)
        if subject_id:
            all_answers = all_answers.filter(question__quiz__subject_id=subject_id)
        questions_solved = all_answers.filter(attempt__started_at__gte=week_ago).count()

        # ── weakest topic (same accumulation pattern as QuizResultView,
        # generalized across every attempt instead of one; topics with fewer
        # than 3 answers are skipped so a single lucky/unlucky guess can't
        # dominate the label) ────────────────────────────────────────────────
        topic_stats = {}
        for ans in all_answers.select_related("question"):
            topic_key = ans.question.topic or "General"
            t = topic_stats.setdefault(topic_key, [0, 0])
            t[1] += 1
            if ans.is_correct:
                t[0] += 1

        weakest_topic = None
        weakest_topic_accuracy = None
        worst_pct = None
        for topic_key, (correct, total) in topic_stats.items():
            if total < 3:
                continue
            pct = correct * 100.0 / total
            if worst_pct is None or pct < worst_pct:
                worst_pct = pct
                weakest_topic = topic_key
                weakest_topic_accuracy = round(pct, 1)

        return Response({
            "streak_days": streak_days,
            "avg_mock_score": avg_mock_score,
            "questions_solved": questions_solved,
            "weakest_topic": weakest_topic,
            "weakest_topic_accuracy": weakest_topic_accuracy,
        })


class StartQuizView(APIView):
    """
    POST /quizzes/:pk/start/

    Creates a new PENDING attempt for the student.

    Multiple attempts are allowed — each call creates a fresh attempt with
    an incremented attempt_number, UNLESS there is already an active
    (PENDING) attempt in progress, in which case we return the existing one
    to prevent ghost attempts from page refreshes.

    Note: Starting a fresh attempt over an ALREADY-SUBMITTED one now requires
    an explicit `{"new_attempt": true}` in the body. Without it, this
    returns the submitted attempt with `already_submitted: true` and creates
    nothing. Reason: the attempt route re-mounts and calls this endpoint on
    every mount, and the browser Back button lands there — so a single stray
    back-click from the result screen silently burned an attempt. That is not
    cosmetic: it inflates attempt_number past `reveal_answers_after`, which
    permanently costs the learner access to the answer key, and it reshuffles
    the question order under a new attempt key. Unlimited retakes remain
    intentional; they just have to be ASKED for (the Reattempt buttons pass
    the flag) rather than happening by accident.

    Phase 4 adds a separate, second condition: `Quiz.max_attempts` (NULL =
    unlimited, 1 = single-attempt mock). It is a QUOTA, not another copy of
    the flag above — see the inline comment at the check for how the two
    compose and why the quota is evaluated first.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def post(self, request, pk):
        quiz = get_object_or_404(
            Quiz.objects.select_related("subject__course__board"),
            pk=pk,
            is_assigned=True,
        )

        from enrollments.services import has_active_subscription, lock_payload
        from accounts.auth_flow import get_active_profile

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                status=403,
            )
        if not has_active_subscription(user=request.user, course=quiz.subject.course, learner_profile=learner):
            return Response(
                lock_payload(user=request.user, course=quiz.subject.course, learner_profile=learner),
                status=402,
            )
        _assert_learner_may_see_quiz(learner, quiz)

        # Lock the learner profile for the whole check-then-create critical
        # section below. Without this, a double-click or duplicate tab fires
        # two concurrent requests that both see "no existing PENDING attempt",
        # both compute the same next attempt_number, and the second INSERT
        # dies on uniq_attempt_per_profile_number — an unhandled
        # IntegrityError → 500, instead of gracefully resuming the attempt
        # the first request already created. Same pattern as the already-
        # fixed capacity-limited-booking races (skills/views.py's
        # ExpertProfile lock, enrollments/payment_views.py's Batch lock).
        from accounts.models import LearnerProfile
        with transaction.atomic():
            LearnerProfile.objects.select_for_update().get(pk=learner.pk)

            # ── Reuse an existing PENDING attempt instead of creating a new
            # one ── Scoped to the active learner profile: without this, a
            # sibling on the same account would resume (and submit into)
            # another child's in-flight attempt.
            existing_pending = QuizAttempt.objects.filter(
                quiz=quiz,
                learner_profile=learner,
                status=QuizAttempt.STATUS_PENDING,
            ).order_by("-attempt_number").first()

            if existing_pending:
                expired = False
                if quiz.time_limit_minutes:
                    from .serializers import SUBMIT_GRACE_SECONDS
                    deadline = existing_pending.started_at + timedelta(
                        minutes=quiz.time_limit_minutes, seconds=SUBMIT_GRACE_SECONDS,
                    )
                    expired = timezone.now() > deadline
                if not expired:
                    # Student refreshed the page or navigated back — resume the same attempt
                    return Response(
                        {
                            "detail": "Resuming existing attempt.",
                            "attempt_id": existing_pending.id,
                            "server_now": timezone.now(),
                            # Practice answers the server already recorded via
                            # CheckAnswerView, so a refreshed practice session
                            # resumes where it was instead of sitting on Q1
                            # behind a 403 "already answered". Only for quizzes
                            # that reveal after each question — those answers
                            # were already shown to this learner.
                            "answered": _recorded_practice_answers(
                                quiz, existing_pending),
                            "started_at": existing_pending.started_at,
                            "expires_at": (
                                existing_pending.started_at
                                + timedelta(minutes=quiz.time_limit_minutes)
                                if quiz.time_limit_minutes else None
                            ),
                        },
                        status=status.HTTP_200_OK,
                    )
                # Missed the deadline without ever calling submit (tab closed,
                # browser crashed, or the auto-submit request itself failed).
                # DISCARD the abandoned attempt rather than resuming it forever
                # (which would permanently block a fresh attempt) OR flipping it
                # to SUBMITTED (what this used to do). A 0-answer "submitted" row
                # is poison: get_status / submitted_ids treat every SUBMITTED
                # attempt as a real completion, so the dashboard reports the quiz
                # as *completed* and QuizHub routes the student to the review
                # screen — locking them out of a quiz they never actually
                # answered. Deleting is safe: a PENDING attempt past its deadline
                # has no answers to preserve (StudentAnswer rows are written by
                # SubmitQuizView.save(), which flips the attempt to SUBMITTED, or
                # by practice-mode CheckAnswerView — and practice quizzes are
                # untimed, so this expiry path never runs for them). It also
                # restores fair attempt numbering: the student's first real
                # attempt is #1 again and gets its answer-key reveal, instead of
                # having #1 silently burned by a ghost. Guarded on the answer
                # count anyway, so a resumed attempt that somehow holds answers is
                # closed out (SUBMITTED), never destroyed.
                # Note: Except where attempts are RATIONED: deleting an expired
                # attempt on a max_attempts quiz let a learner open the paper,
                # read it, let it lapse and start again with a full clock —
                # forever, since only SUBMITTED attempts count toward the
                # quota. There the lapse burns the attempt (score 0).
                if existing_pending.answers.exists() or quiz.max_attempts is not None:
                    existing_pending.score = existing_pending.score or 0
                    existing_pending.status = QuizAttempt.STATUS_SUBMITTED
                    existing_pending.submitted_at = timezone.now()
                    existing_pending.save(
                        update_fields=["score", "status", "submitted_at"])
                else:
                    existing_pending.delete()

            # Create a new attempt (first attempt or re-attempt after submitting).
            # Attempt numbering is per profile — each child counts from 1.
            last_attempt = QuizAttempt.objects.filter(
                quiz=quiz,
                learner_profile=learner
            ).order_by("-attempt_number").first()

            # ── Attempt QUOTA (Quiz.max_attempts, Phase 4) ────────────────
            # Checked BEFORE the `new_attempt` intent gate below, because the
            # two are different questions and the quota is the harder no:
            #
            #   max_attempts  = "how many attempts is this learner ENTITLED
            #                    to" — a mock-test rule, NULL = unlimited.
            #   new_attempt   = "did the learner ASK for another one" — a
            #                    UI-safety flag that stops a Back-button
            #                    re-mount from burning an attempt.
            #
            # So they compose rather than compete: no quota → the intent gate
            # decides (unchanged); quota exhausted → refused even WITH
            # `new_attempt: true`, since a deliberate retake request cannot
            # manufacture an entitlement. Deliberately NOT a second copy of
            # the intent gate, and the intent gate was not widened into a
            # quota — `new_attempt` still means exactly what it did.
            #
            # Counts SUBMITTED attempts, not last_attempt.attempt_number:
            # numbering can have gaps (an expired 0-answer ghost is deleted
            # above), and a quota must count real completions.
            #
            # Placed after the resume branch, so a learner mid-attempt on a
            # single-attempt mock can still resume it — the quota bounds how
            # many attempts they get, not whether they may finish one.
            if quiz.max_attempts is not None:
                submitted_count = QuizAttempt.objects.filter(
                    quiz=quiz,
                    learner_profile=learner,
                    status=QuizAttempt.STATUS_SUBMITTED,
                ).count()
                if submitted_count >= quiz.max_attempts:
                    # 200 + `already_submitted`, matching the intent gate's
                    # existing shape so current clients keep routing to the
                    # result screen; `attempts_exhausted` is the new signal
                    # for a client that wants to explain WHY.
                    return Response(
                        {
                            "detail": (
                                "You have used all "
                                f"{quiz.max_attempts} attempt(s) for this test."
                            ),
                            "already_submitted": True,
                            "attempts_exhausted": True,
                            "max_attempts": quiz.max_attempts,
                            "attempts_used": submitted_count,
                            "attempt_id": (
                                last_attempt.id if last_attempt else None
                            ),
                            "attempt_number": (
                                last_attempt.attempt_number
                                if last_attempt else None
                            ),
                            "started_at": (
                                last_attempt.started_at if last_attempt else None
                            ),
                            "expires_at": None,
                        },
                        status=status.HTTP_200_OK,
                    )

            # A retake over a finished attempt must be deliberate — see the
            # class docstring. Only guards the RETAKE case: with no prior
            # attempt at all, last_attempt is None and the first attempt is
            # created as before, so a learner starting a quiz normally is
            # unaffected and no caller needs updating for that path.
            if (
                last_attempt is not None
                and last_attempt.status == QuizAttempt.STATUS_SUBMITTED
                and not request.data.get("new_attempt")
            ):
                return Response(
                    {
                        "detail": "You have already submitted this quiz.",
                        "already_submitted": True,
                        "attempt_id": last_attempt.id,
                        "attempt_number": last_attempt.attempt_number,
                        "started_at": last_attempt.started_at,
                        "expires_at": None,
                    },
                    status=status.HTTP_200_OK,
                )

            new_attempt_number = (
                last_attempt.attempt_number + 1) if last_attempt else 1

            new_attempt = QuizAttempt.objects.create(
                quiz=quiz,
                student=request.user,
                learner_profile=learner,
                attempt_number=new_attempt_number
            )

        return Response(
            {
                "detail": "Quiz started successfully.",
                "attempt_id": new_attempt.id,
                # The client's countdown must run on the SERVER's clock: a
                # phone 30s slow auto-submitted after the grace window and
                # lost the whole paper to a 400.
                "server_now": timezone.now(),
                "answered": [],
                "started_at": new_attempt.started_at,
                "expires_at": (
                    new_attempt.started_at + timedelta(minutes=quiz.time_limit_minutes)
                    if quiz.time_limit_minutes else None
                ),
            },
            status=status.HTTP_200_OK,
        )


def _recorded_practice_answers(quiz, attempt):
    """The answers CheckAnswerView already stored on a pending attempt,
    with the feedback that was already shown for each. Empty unless the quiz
    reveals after each question — anything else would leak the key."""
    if quiz.quiz_type != Quiz.TYPE_PRACTICE or not quiz.instant_feedback_enabled:
        return []
    rows = []
    for a in attempt.answers.select_related("question").prefetch_related(
            "question__choices"):
        correct = next((c for c in a.question.choices.all() if c.is_correct), None)
        rows.append({
            "question": a.question_id,
            "selected_choice": a.selected_choice_id,
            "is_correct": a.is_correct,
            "correct_choice": {
                "id": correct.id if correct else None,
                "text": correct.text if correct else "",
            },
            "explanation": a.question.explanation,
        })
    return rows


class SubmitQuizView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def post(self, request, pk):
        quiz = get_object_or_404(
            Quiz.objects.select_related("subject__course__board"),
            pk=pk,
            is_assigned=True,
        )

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                status=403,
            )
        # A PENDING attempt can only exist via StartQuizView, which already
        # gates this — checked again here for the same reason
        # SubmitAssignmentView re-checks: submit shouldn't trust that create
        # was the only door.
        _assert_learner_may_see_quiz(learner, quiz)

        serializer = QuizSubmitSerializer(
            data=request.data,
            context={"request": request, "quiz": quiz},
        )
        serializer.is_valid(raise_exception=True)
        attempt = serializer.save()

        return Response(
            {
                "detail": "Quiz submitted successfully.",
                "score": attempt.score,
                "total_marks": quiz.total_marks,
            },
            status=status.HTTP_200_OK,
        )


class CheckAnswerView(APIView):
    """
    POST /quizzes/:pk/questions/:qid/check/

    Practice-mode instant feedback. Records the answer against the
    student's active attempt (so a refresh doesn't lose progress and time
    tracking still feeds the results analytics) and immediately returns
    correctness + the explanation — something the public quiz serializer
    deliberately withholds for mock-style tests.

    Only usable on PRACTICE-type quizzes; mock exams must never leak the
    correct answer before the full paper is submitted.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def post(self, request, pk, qid):
        quiz = get_object_or_404(Quiz, pk=pk, is_assigned=True)

        if quiz.quiz_type != Quiz.TYPE_PRACTICE:
            raise PermissionDenied(
                "Instant feedback is only available in practice-mode quizzes."
            )

        # Phase 4: a practice quiz may also be configured to hold answers
        # back (`reveal_answers` = after_submit / never). Checked through the
        # model helper so this endpoint and QuizResultView can never disagree
        # about what the two reveal fields mean.
        if not quiz.instant_feedback_enabled:
            raise PermissionDenied(
                "This quiz does not reveal answers until it is submitted."
            )

        question = get_object_or_404(
            Question.objects.prefetch_related("choices"), pk=qid, quiz=quiz
        )

        choice_id = request.data.get("selected_choice")
        choice = get_object_or_404(Choice, pk=choice_id, question=question)

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                status=403,
            )

        # StartQuizView already required an active subscription to create
        # the attempt, but a practice attempt is untimed and quizzes never
        # expire — re-checking here closes the gap where a subscription
        # lapses while an attempt sits open indefinitely.
        from enrollments.services import has_active_subscription
        if not has_active_subscription(
            user=request.user, course=quiz.subject.course, learner_profile=learner,
        ):
            raise PermissionDenied("Your subscription for this course has expired.")

        attempt = QuizAttempt.objects.filter(
            quiz=quiz, learner_profile=learner, status=QuizAttempt.STATUS_PENDING,
        ).order_by("-attempt_number").first()
        if not attempt:
            raise ValidationError("Start the quiz first.")

        time_spent = request.data.get("time_spent", 0)
        try:
            time_spent = max(0, int(time_spent))
        except (TypeError, ValueError):
            time_spent = 0

        # First answer is final — the frontend already enforces this client
        # side (feedback locks the question), this closes the same rule
        # server side so a direct API call can't re-answer after seeing the
        # correct choice, which would otherwise let practice "accuracy"
        # (fed into teacher-facing analytics) be gamed for free.
        existing = StudentAnswer.objects.filter(
            attempt=attempt, question=question
        ).first()
        if existing:
            raise PermissionDenied("This question has already been answered.")

        # Two near-simultaneous taps both pass the check above; the unique
        # (attempt, question) constraint then refuses the second, which must
        # read as "already answered", not a 500.
        try:
            with transaction.atomic():
                StudentAnswer.objects.create(
                    attempt=attempt, question=question,
                    selected_choice=choice,
                    is_correct=choice.is_correct,
                    time_spent_seconds=time_spent,
                )
        except IntegrityError:
            raise PermissionDenied("This question has already been answered.")

        correct_choice = next(
            (c for c in question.choices.all() if c.is_correct), None
        )

        return Response({
            "is_correct": choice.is_correct,
            "correct_choice": {
                "id": correct_choice.id if correct_choice else None,
                "text": correct_choice.text if correct_choice else "",
            },
            "explanation": question.explanation,
        })


class QuizDetailView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request, pk):
        quiz = get_object_or_404(
            Quiz.objects
            .select_related("subject", "subject__course__board", "created_by")
            .prefetch_related("questions__choices"),
            pk=pk,
            is_assigned=True,
        )

        # The owning teacher gets the full question set INCLUDING is_correct
        # and the explanation. This endpoint used to hand the teacher the
        # student serializer, which deliberately strips both — so the
        # teacher's own "View quiz" screen could never highlight an answer or
        # render the "Correct answer" pill, on a quiz they wrote themselves.
        # Ownership is already enforced immediately below, and the student
        # branch is untouched.
        if _in_teacher_context(request):
            # Reading the key is open to any CURRENT teacher of the subject —
            # the list already shows co-teachers' quizzes, and the owner-only
            # gate made "View quiz" error for every one of them.
            if quiz.created_by != request.user and not teaches_subject(
                    request.user, quiz.subject):
                raise PermissionDenied("Not authorized for this quiz.")

            from .serializers import QuizDetailTeacherSerializer
            return Response(
                QuizDetailTeacherSerializer(quiz, context={"request": request}).data
            )
        else:
            from enrollments.services import has_active_subscription, lock_payload
            from accounts.auth_flow import get_active_profile

            learner = get_active_profile(request)
            if learner is None:
                return Response(
                    {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                    status=403,
                )
            if not has_active_subscription(user=request.user, course=quiz.subject.course, learner_profile=learner):
                return Response(
                    lock_payload(user=request.user, course=quiz.subject.course, learner_profile=learner),
                    status=402,
                )
            _assert_learner_may_see_quiz(learner, quiz)

        serializer = QuizDetailSerializer(
            quiz,
            context={"request": request},
        )

        return Response(serializer.data)


class QuizDetailDraftView(APIView):
    """
    GET /quizzes/:pk/draft/

    Teacher-only: returns full quiz data (including correct answers) for
    an UNPUBLISHED quiz so the teacher can preview before publishing.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request, pk):
        require_teacher_context(request)

        # Allow fetching whether published or not
        quiz = get_object_or_404(
            Quiz.objects
            .select_related("subject", "subject__course__board", "created_by")
            .prefetch_related("questions__choices"),
            pk=pk,
        )

        # The creator always has access; teaches_subject is the fallback that
        # matches TeacherQuizAttemptsView and TeacherQuizAnalyticsView on this
        # same quiz resource. A bare created_by check 403'd for every
        # teacher, including the quiz's own subject teacher, on any
        # academy-seeded quiz, where created_by is NULL. Read access here
        # grants nothing extra: the builder's save path still gates on
        # created_by independently.
        if quiz.created_by != request.user and not teaches_subject(
            request.user, quiz.subject
        ):
            raise PermissionDenied("Not authorized for this quiz.")

        # Reuse the same serializer — teacher gets choices with is_correct
        from .serializers import QuizDetailTeacherSerializer
        serializer = QuizDetailTeacherSerializer(
            quiz,
            context={"request": request},
        )

        return Response(serializer.data)


class QuizResultView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request, pk):
        quiz = get_object_or_404(
            Quiz.objects.select_related(
                "subject", "subject__course__board", "created_by"),
            pk=pk,
        )

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                status=403,
            )

        # Support ?attempt=<id> to view a specific attempt — the active
        # profile's own attempts only, so one child can't open a sibling's
        # results by guessing an attempt id.
        attempt_id = request.query_params.get("attempt")

        if attempt_id:
            attempt = get_object_or_404(
                QuizAttempt.objects
                .prefetch_related(
                    "answers__question__choices",
                    "answers__selected_choice",
                ),
                id=attempt_id,
                quiz=quiz,
                learner_profile=learner,
                status=QuizAttempt.STATUS_SUBMITTED,
            )
        else:
            attempt = (
                QuizAttempt.objects
                .filter(
                    quiz=quiz,
                    learner_profile=learner,
                    status=QuizAttempt.STATUS_SUBMITTED,
                )
                .prefetch_related(
                    "answers__question__choices",
                    "answers__selected_choice",
                )
                .order_by("-attempt_number")
                .first()
            )

        if not attempt:
            raise ValidationError("No submitted attempt found.")

        # Retakes are unlimited by design (see StartQuizView) — the answer
        # key is only revealed on a student's first `reveal_answers_after`
        # attempts, so reading it can't be combined with a fresh retake for
        # a free score. Practice mode is exempt: instant per-question
        # feedback is that mode's whole point, already scoped separately
        # (CheckAnswerView), not this end-of-attempt review.
        #
        # That rule now also has to respect `reveal_answers="never"`, so it
        # lives on the model (Quiz.answers_revealed_for) rather than inline
        # here — one place where the timing mode and the attempt budget
        # combine. Same behaviour as before for every existing quiz.
        answers_revealed = quiz.answers_revealed_for(attempt.attempt_number)

        result_questions = []
        topic_stats = {}      # topic -> [correct, total]
        difficulty_stats = {}  # difficulty -> [correct, total]
        wrong_question_ids = []

        for answer in attempt.answers.all():
            q = answer.question
            correct_choice = next(
                (c for c in q.choices.all() if c.is_correct),
                None
            )
            result_questions.append({
                "id": q.id,
                "text": q.text,
                "selected_choice": answer.selected_choice.text,
                "correct_choice": (
                    correct_choice.text
                    if answers_revealed and correct_choice else ""
                ),
                "is_correct": answer.is_correct,
                "explanation": q.explanation if answers_revealed else "",
                "topic": q.topic,
                "difficulty": q.difficulty,
                "time_spent_seconds": answer.time_spent_seconds,
                "marked_for_review": answer.marked_for_review,
            })

            if not answer.is_correct:
                wrong_question_ids.append(q.id)

            topic_key = q.topic or "General"
            t = topic_stats.setdefault(topic_key, [0, 0])
            t[1] += 1
            if answer.is_correct:
                t[0] += 1

            d = difficulty_stats.setdefault(q.difficulty, [0, 0])
            d[1] += 1
            if answer.is_correct:
                d[0] += 1

        topic_breakdown = [
            {"topic": k, "correct": v[0], "total": v[1],
             "pct": round(v[0] * 100.0 / v[1], 1) if v[1] else 0}
            for k, v in topic_stats.items()
        ]
        difficulty_order = {"easy": 0, "medium": 1, "hard": 2}
        difficulty_breakdown = sorted(
            (
                {"difficulty": k, "correct": v[0], "total": v[1],
                 "pct": round(v[0] * 100.0 / v[1], 1) if v[1] else 0}
                for k, v in difficulty_stats.items()
            ),
            key=lambda row: difficulty_order.get(row["difficulty"], 9),
        )

        # ── S3 (Phase 9) extras ───────────────────────────────────────────
        # Chapters come off the QUIZ (see the note on "chapters" below).
        attach_chapter_tags([quiz])
        chapters_payload = serialize_tags(quiz)
        # The legacy `chapter` FK fallback that used to sit here went with the
        # column in Phase 10. Tags are now the only representation: migration
        # 0028 backfilled every chaptered quiz and QuizCreateSerializer writes
        # a tag on create, so serialize_tags() is complete on its own.

        # `result_questions` is answered-only by design, so blanks are the
        # paper's size minus what was answered — a timer expiry can leave the
        # whole paper blank, and S3's "Blank N" chip has to say so.
        from .serializers import negative_marks_for
        penalty_rate = negative_marks_for(quiz)
        answered_total = len(result_questions)
        blank_count = max(quiz.questions.count() - answered_total, 0)
        marked_count = sum(
            1 for row in result_questions if row.get("marked_for_review"))

        # started_at is auto_now_add, so it is always set; submitted_at is not
        # (an attempt still in progress cannot reach this view, but a row
        # closed by the expiry sweep can have been saved oddly).
        time_taken_seconds = None
        if attempt.submitted_at and attempt.started_at:
            time_taken_seconds = max(
                int((attempt.submitted_at - attempt.started_at).total_seconds()), 0)

        # The attempt immediately before this one, by attempt_number — NOT by
        # submitted_at, which the expiry sweep can reorder (see
        # get_last_attempt_at in serializers.py for the same trap).
        previous_percent = None
        if quiz.total_marks:
            prev = (
                QuizAttempt.objects
                .filter(quiz=quiz, learner_profile=learner,
                        status=QuizAttempt.STATUS_SUBMITTED,
                        attempt_number__lt=attempt.attempt_number)
                .order_by("-attempt_number")
                .first()
            )
            if prev:
                previous_percent = round(prev.score * 100.0 / quiz.total_marks, 1)

        # ── class average + percentile across all submitted attempts ──────
        # ONE score per learner: their FIRST submitted attempt, so a classmate
        # retaking ten times does not count ten times (this used to pool
        # every attempt of everyone). For the viewer it is the attempt being
        # viewed, so "you vs the class" compares like with like.
        rows = (
            QuizAttempt.objects
            .filter(quiz=quiz, status=QuizAttempt.STATUS_SUBMITTED)
            .order_by("attempt_number", "submitted_at")
            .values_list("learner_profile_id", "student_id", "score")
        )
        by_learner = {}
        for lp_id, student_id, score in rows:
            by_learner.setdefault(lp_id or f"u{student_id}", score)
        by_learner[attempt.learner_profile_id or f"u{attempt.student_id}"] = attempt.score
        all_scores = list(by_learner.values())
        class_avg_percent = 0.0
        percentile = 0.0
        scored_higher_than = 0.0
        if quiz.total_marks and all_scores:
            pct_scores = [s * 100.0 / quiz.total_marks for s in all_scores]
            class_avg_percent = round(sum(pct_scores) / len(pct_scores), 1)
            better_count = sum(1 for s in all_scores if s > attempt.score)
            percentile = round(better_count * 100.0 / len(all_scores), 1)
            worse_count = sum(1 for s in all_scores if s < attempt.score)
            scored_higher_than = round(worse_count * 100.0 / len(all_scores), 1)

        # ── score trend: this LEARNER PROFILE's last 8 submitted attempts in
        # the same subject (across quizzes), plus the class average for each ──
        recent_attempts = list(
            QuizAttempt.objects
            .filter(
                learner_profile=learner,
                status=QuizAttempt.STATUS_SUBMITTED,
                quiz__subject=quiz.subject,
            )
            .select_related("quiz")
            .order_by("-submitted_at")[:8]
        )
        recent_attempts.reverse()

        score_trend = []
        for a in recent_attempts:
            if not a.quiz.total_marks:
                continue
            pct = round(a.score * 100.0 / a.quiz.total_marks, 1)
            sibling_scores = list(
                QuizAttempt.objects
                .filter(quiz=a.quiz, status=QuizAttempt.STATUS_SUBMITTED)
                .values_list("score", flat=True)
            )
            class_avg = (
                round(sum(sibling_scores) * 100.0 /
                      (len(sibling_scores) * a.quiz.total_marks), 1)
                if sibling_scores else 0
            )
            score_trend.append({
                "quiz_id": a.quiz.id,
                "quiz_title": a.quiz.title,
                "submitted_at": a.submitted_at,
                "pct": pct,
                "class_avg_pct": class_avg,
            })

        data = {
            "quiz_id": quiz.id,
            "title": quiz.title,
            "subject_name": quiz.subject.name,
            "course_title": quiz.subject.course.title if quiz.subject.course_id else "",
            "board_name": board_name_via(quiz, "subject", "course"),
            "teacher_name": quiz.created_by.email if quiz.created_by else "",
            "quiz_type": quiz.quiz_type,
            "total_marks": quiz.total_marks,
            "score": attempt.score,
            "submitted_at": attempt.submitted_at,
            "attempt_number": attempt.attempt_number,
            "answers_revealed": answers_revealed,
            # `questions` below only holds the questions this attempt ANSWERED
            # (it is built from attempt.answers). The result screen used its
            # length as the denominator for accuracy, so answering 5 of 20
            # correctly rendered "100%" directly above "5 / 20 marks", and a
            # timer expiry with zero answers rendered "NaN%". questions_total
            # is the paper's real size; `questions` stays answered-only so the
            # topic/difficulty breakdowns keep measuring what was attempted.
            "questions_total": quiz.questions.count(),
            "questions": result_questions,
            # Negative marking, as it was applied: the per-wrong rate (0 on
            # practice — negative_marks_for() owns that gate) and the total
            # it cost. Without these a mock score of 3.5 next to "5 correct"
            # looked like a scoring bug.
            "negative_marks_per_wrong": float(penalty_rate),
            "wrong_count": len(wrong_question_ids),
            "penalty_deducted": float(penalty_rate * len(wrong_question_ids)),
            "class_avg_percent": class_avg_percent,
            "percentile": percentile,
            "scored_higher_than": scored_higher_than,
            "topic_breakdown": topic_breakdown,
            "difficulty_breakdown": difficulty_breakdown,
            "score_trend": score_trend,
            "wrong_question_ids": wrong_question_ids,
            # ── S3 (Phase 9) ────────────────────────────────────────────────
            # The quiz's chapters, each carrying is_custom so the result screen
            # can mark a teacher-created chapter and offer "Practise" straight
            # into S1's chapter practice.
            #
            # These are QUIZ-level, not per-question: Phase 3 deliberately put
            # chapter tagging on Quiz (see TeacherQuestionBankView.list's own
            # note, and the user's Phase 3 decision to keep chapters additive).
            # So every question in this attempt shares these chapters, and a
            # per-question "which chapter did I lose marks in" split is NOT
            # derivable from the model. `topic_breakdown` above is the real
            # per-question grouping and is what the breakdown must be built on.
            # Attributing marks per chapter would need chapter tags on
            # Question, which is a Phase 3 schema decision, not a Phase 9 one.
            "chapters": chapters_payload,
            "blank_count": blank_count,
            "marked_count": marked_count,
            "time_taken_seconds": time_taken_seconds,
            "time_limit_minutes": quiz.time_limit_minutes,
            # Previous submitted attempt's percent, for the hero's
            # "Better than last time — up N marks" verdict. None when this is
            # the first attempt, which must render as no verdict rather than
            # as a 0% improvement.
            "previous_percent": previous_percent,
        }

        serializer = QuizResultSerializer(data=data)
        serializer.is_valid(raise_exception=True)

        return Response(serializer.data)


class StudentQuizSubjectsView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request):
        # FIX: query all enrolled subjects directly instead of filtering
        # through quizzes — so subjects without quizzes also appear
        from django.utils import timezone as _tz
        from enrollments.models import Subscription as _Sub
        from accounts.auth_flow import get_active_profile

        # Scoped to the ACTIVE PROFILE, not the account — every other
        # student view in this file does this (e.g. StudentDashboardView);
        # filtering on `course__subscriptions__user` alone leaked sibling
        # profiles' subject/teacher metadata into each other's picker.
        learner = get_active_profile(request)
        if learner is None:
            return Response([], status=403)

        subjects = (
            Subject.objects
            .filter(
                course__subscriptions__learner_profile=learner,
                course__subscriptions__status=_Sub.STATUS_ACTIVE,
                course__subscriptions__expires_at__gt=_tz.now(),
            )
            .select_related("course__board")
            .prefetch_related("teaching_assignments__teacher")
            .distinct()
        )

        data = []
        for subject in subjects:
            teacher_rel = next(
                (ta for ta in subject.teaching_assignments.all()
                 if ta.batch_id is None and ta.is_active),
                None,
            )
            teacher_name = (
                teacher_rel.teacher.email if teacher_rel else ""
            )
            data.append({
                "id": subject.id,
                "subject": subject.name,
                # This picker spans every enrolled course, so "Mathematics"
                # legitimately appears more than once — the course+board pair
                # is the only thing that tells the two rows apart.
                "course_title": subject.course.title if subject.course_id else "",
                "board_name": board_name_via(subject, "course"),
                "teacher": teacher_name,
            })

        return Response(data)


class StudentQuizAttemptsView(APIView):
    """
    GET /student/quizzes/:pk/attempts/

    Returns all SUBMITTED attempts for the current student on a given quiz.
    Used by QuizAttempts.jsx so students can review past attempts.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request, pk):
        quiz = get_object_or_404(
            Quiz.objects.select_related("subject"), pk=pk, is_assigned=True,
        )

        learner = get_active_profile(request)
        if learner is None:
            return Response(
                {"detail": "Select a learner profile.", "lock_reason": "no_learner_profile"},
                status=403,
            )

        # Pre-existing cross-batch leak, fixed here: this was the ONE student
        # per-object quiz endpoint with no batch check at all, so a Batch-B
        # learner holding a Batch-A quiz UUID got its title, quiz_type and
        # total_marks back (and confirmation the quiz exists). Every sibling
        # endpoint — StartQuizView, SubmitQuizView, QuizDetailView — has
        # asserted this since Quiz.batch started being written.
        _assert_learner_may_see_quiz(learner, quiz)

        attempts = (
            QuizAttempt.objects
            .filter(
                quiz=quiz,
                learner_profile=learner,
                status=QuizAttempt.STATUS_SUBMITTED,
            )
            .select_related("student", "learner_profile")
            .order_by("attempt_number")
        )

        data = [
            {
                "id": a.id,
                "attempt_number": a.attempt_number,
                "student_name": _attempt_learner_name(a),
                "submitted_at": a.submitted_at,
                "score": a.score,
                "total_marks": quiz.total_marks,
                "time_taken": None,
            }
            for a in attempts
        ]

        return Response({"title": quiz.title, "quiz_type": quiz.quiz_type, "attempts": data})


class TeacherQuizAttemptsView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request, pk):
        user = request.user

        require_teacher_context(request)

        quiz = get_object_or_404(
            Quiz.objects.select_related("subject"),
            id=pk
        )

        if not teaches_subject(user, quiz.subject):
            raise PermissionDenied("Not assigned to this subject.")

        # Grouped by LEARNER PROFILE, not by account (theme T2). One email can
        # own several profiles — siblings on a parent account. This used to
        # group on student_id and name the row from the account's DEFAULT
        # profile, so Riya (default, 4/10) and her brother Arjun (10/10)
        # collapsed into a single row reading "Riya · 2 attempts · best 10/10".
        # Legacy attempts written before QuizAttempt.learner_profile existed
        # have it NULL; those still group per account (there is nothing finer
        # to group them by) and are named from the default profile as before.
        summaries = list(
            QuizAttempt.objects
            .filter(quiz=quiz, status=QuizAttempt.STATUS_SUBMITTED)
            .values("learner_profile_id", "student_id", "student__email")
            .annotate(
                latest_submitted_at=Max("submitted_at"),
                best_score=Max("score"),
                average_score=Avg("score"),
                attempts_count=Count("id"),
            )
            .order_by("student__email")
        )

        from accounts.models import LearnerProfile

        # Names for the profiles that actually took an attempt…
        profile_ids = [s["learner_profile_id"] for s in summaries if s["learner_profile_id"]]
        profile_names = {
            lp.id: (lp.full_name or "").strip() or lp.display_name
            for lp in LearnerProfile.objects.filter(id__in=profile_ids)
        }
        # …and the default-profile fallback, for legacy NULL rows only.
        legacy_account_ids = [
            s["student_id"] for s in summaries if not s["learner_profile_id"]
        ]
        default_names = {}
        if legacy_account_ids:
            for lp in (
                LearnerProfile.objects
                .filter(account_id__in=legacy_account_ids, is_active=True)
                .order_by("account_id", "-is_default", "created_at")
            ):
                default_names.setdefault(
                    lp.account_id, (lp.full_name or "").strip() or lp.display_name
                )

        data = []
        for s in summaries:
            lp_id = s["learner_profile_id"]
            name = (
                profile_names.get(lp_id) if lp_id
                else default_names.get(s["student_id"])
            )
            data.append({
                # The drill-down key. It is the LEARNER PROFILE id whenever
                # there is one — TeacherStudentAttemptsView accepts either
                # (see its queryset), so a legacy row keeps working on the
                # account id.
                "student_id": lp_id or s["student_id"],
                "learner_profile_id": lp_id,
                "account_id": s["student_id"],
                "student_name": name or s["student__email"],
                "student_email": s["student__email"],
                "latest_submitted_at": s["latest_submitted_at"],
                "best_score": s["best_score"],
                "average_score": round(s["average_score"] or 0, 2),
                "attempts_count": s["attempts_count"],
                "total_marks": quiz.total_marks,
            })

        return Response(data)


class TeacherStudentAttemptsView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]
    serializer_class = TeacherQuizAttemptSerializer

    def get_queryset(self):
        user = self.request.user
        quiz_id = self.kwargs["quiz_id"]
        student_id = self.kwargs["student_id"]

        quiz = get_object_or_404(
            Quiz.objects.select_related("subject"),
            id=quiz_id
        )

        if not teaches_subject(user, quiz.subject):
            raise PermissionDenied("Not assigned to this subject.")

        # `student_id` in the URL is whatever key TeacherQuizAttemptsView put
        # on the roster row: a LEARNER PROFILE id for any modern attempt, or
        # the account id for legacy rows that predate
        # QuizAttempt.learner_profile. Matching either keeps sibling rows
        # separate (a profile id can only ever match one child) without
        # breaking the legacy drill-down. The two ids come from different
        # tables, so a UUID can't be ambiguous between them.
        return (
            QuizAttempt.objects
            .filter(
                Q(learner_profile_id=student_id)
                | Q(learner_profile__isnull=True, student_id=student_id),
                quiz=quiz,
                status=QuizAttempt.STATUS_SUBMITTED,
            )
            .select_related("student", "learner_profile")
            .order_by("attempt_number")
        )


class TeacherQuizAttemptDetailView(APIView):
    # IsTeacherContext is NOT optional here even though teaches_subject() is
    # checked below: this endpoint returns another learner's full name, score
    # and every answer they gave. Without the context gate, a teacher whose
    # own child uses the same browser profile could read any classmate's
    # attempt while switched into LEARNER context — i.e. without ever passing
    # the teacher-password gate. Every other teacher endpoint in this file
    # already requires it; this one was the only omission.
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]

    def get(self, request, pk):
        attempt = get_object_or_404(
            QuizAttempt.objects
            .select_related("student", "learner_profile", "quiz")
            .prefetch_related(
                "answers__question__choices",
                "answers__selected_choice",
            ),
            id=pk
        )

        if not teaches_subject(request.user, attempt.quiz.subject):
            raise PermissionDenied("Not authorized.")

        # Keyed by question so SKIPPED questions can be folded back in below.
        answer_by_question = {a.question_id: a for a in attempt.answers.all()}

        result_questions = []

        # Iterate the QUIZ's questions, not the attempt's answers. Iterating
        # answers meant an unanswered question simply vanished from the
        # review, so a 3-of-10 attempt rendered as a 3-question quiz and the
        # teacher had no way to see what the student skipped.
        for question in attempt.quiz.questions.all().order_by("order"):
            correct_choice = next(
                (c for c in question.choices.all() if c.is_correct), None
            )
            answer = answer_by_question.get(question.id)
            result_questions.append({
                "question": question.text,
                "options": [c.text for c in question.choices.all()],
                # None (not "") for a skip, so the client can tell "left
                # blank" apart from "chose an option whose text is empty".
                "selected": answer.selected_choice.text if answer else None,
                "correct": correct_choice.text if correct_choice else "",
                # Authoritative correctness, straight off StudentAnswer. The
                # review screen used to re-derive this by string-comparing the
                # selected option's TEXT against the correct option's text, so
                # two options worded identically made the review contradict
                # the score that was actually recorded.
                "is_correct": bool(answer and answer.is_correct),
                "answered": answer is not None,
            })

        # Mirrors QuizResultView's own computation exactly (views.py's student
        # -facing result, ~line 2121): started_at is auto_now_add so it is
        # always set, submitted_at is not for a row closed oddly by the expiry
        # sweep. Neither this nor the aggregate roster endpoint exposed a
        # duration before — the design's per-attempt review shows one, and the
        # data to back it already existed on the model, just unexposed.
        time_taken_seconds = None
        if attempt.submitted_at and attempt.started_at:
            time_taken_seconds = max(
                int((attempt.submitted_at - attempt.started_at).total_seconds()), 0)

        return Response({
            "student_name": _attempt_learner_name(attempt),
            "score": attempt.score,
            "total": attempt.quiz.total_marks,
            "submitted_at": attempt.submitted_at,
            "attempt_number": attempt.attempt_number,
            "time_taken_seconds": time_taken_seconds,
            "questions": result_questions,
        })


def _attempted_profile_ids(attempts):
    """Learner-profile ids behind a list of attempts, falling back to the
    student's default profile for legacy attempts written before
    QuizAttempt.learner_profile existed (learner_profile is NULL there) —
    same fallback `_attempt_learner_name` above already relies on, needed
    here too so old attempts aren't invisible to attempted/not-attempted
    counting."""
    ids = set()
    for a in attempts:
        if a.learner_profile_id:
            ids.add(a.learner_profile_id)
        else:
            lp = a.student.default_learner_profile()
            if lp:
                ids.add(lp.id)
    return ids


def _quiz_audience_profile_ids(quiz):
    """Learner profiles this quiz is actually addressed to.

    Active enrollees of the course, narrowed by the quiz's batch scope with
    the SAME rule the student list applies (visibility.batch_scope_q): a
    course-wide quiz reaches everyone; a batch-scoped one reaches only
    learners placed in one of its batches. Reminders and the "% of the
    batch" figures used to count the whole course, so a batch-A quiz nudged
    batch B about a quiz batch B cannot open.
    """
    qs = (Enrollment.objects
          .filter(course=quiz.subject.course, status="ACTIVE")
          .exclude(learner_profile__isnull=True))
    batch_ids = list(quiz.batches.values_list("id", flat=True))
    if batch_ids:
        qs = qs.filter(batch_id__in=batch_ids)
    return set(qs.values_list("learner_profile_id", flat=True))


class TeacherQuizAnalyticsView(APIView):
    """
    GET /teacher/quizzes/:pk/analytics/

    Item analysis (per-question % correct), score distribution, and the
    not-yet-attempted roster for one quiz — the aggregate companion to
    TeacherQuizAttemptsView's per-student roster.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(
            Quiz.objects.select_related("subject", "subject__course__board"), pk=pk
        )

        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("Not assigned to this subject.")

        submitted_attempts = list(
            QuizAttempt.objects.filter(
                quiz=quiz, status=QuizAttempt.STATUS_SUBMITTED,
            ).select_related("student").prefetch_related("answers")
        )

        # One grouped query for the whole item analysis — this used to run two
        # COUNTs per question (51 queries on a 25-question quiz).
        answer_stats = {
            row["question_id"]: row
            for row in (
                StudentAnswer.objects
                .filter(
                    question__quiz=quiz,
                    attempt__status=QuizAttempt.STATUS_SUBMITTED,
                )
                .values("question_id")
                .annotate(
                    total=Count("id"),
                    correct=Count("id", filter=Q(is_correct=True)),
                )
            )
        }

        items = []
        for q in quiz.questions.all().order_by("order"):
            row = answer_stats.get(q.id)
            total = row["total"] if row else 0
            correct = row["correct"] if row else 0
            items.append({
                "id": q.id,
                "order": q.order + 1,
                "text": q.text,
                "pct_correct": round(correct * 100.0 / total, 1) if total else 0,
                # How many submitted attempts actually answered this question.
                # The client needs it to tell "0% got this right" apart from
                # "nobody has answered this yet" — pct_correct is 0 in both
                # cases, so a brand-new quiz with zero attempts tripped the
                # "< 40% correct" rule on every single question and reported
                # "Flagged questions: 25".
                "answers_count": total,
            })

        enrolled_profile_ids = _quiz_audience_profile_ids(quiz)
        attempted_profile_ids = _attempted_profile_ids(submitted_attempts)
        total_students = len(enrolled_profile_ids)
        attempted_count = len(enrolled_profile_ids & attempted_profile_ids)

        pct_scores = []
        durations = []
        if quiz.total_marks:
            for a in submitted_attempts:
                pct_scores.append(a.score * 100.0 / quiz.total_marks)
        for a in submitted_attempts:
            durations.append(sum(ans.time_spent_seconds for ans in a.answers.all()))

        class_average = round(sum(pct_scores) / len(pct_scores), 1) if pct_scores else 0
        sorted_scores = sorted(pct_scores)
        n = len(sorted_scores)
        if n:
            mid = n // 2
            median = sorted_scores[mid] if n % 2 else (sorted_scores[mid - 1] + sorted_scores[mid]) / 2
            median = round(median, 1)
        else:
            median = 0
        avg_time_seconds = round(sum(durations) / len(durations)) if durations else None

        # Half-open buckets [lo, hi), with the top one closed at 100. The old
        # inclusive ranges — (0,20), (21,40), (41,60)… — left the open
        # intervals 20–21, 40–41, 60–61 and 80–81 in NO bucket at all, so a
        # score of 20.5% (a real value: pct_scores are floats) was silently
        # dropped and the chart's columns summed to less than the attempt
        # count.
        buckets = [("0–19", 0, 20), ("20–39", 20, 40), ("40–59", 40, 60), ("60–79", 60, 80)]
        # Negative marking (Phase 4) lets pct_scores go below 0, which used to
        # fall into none of the buckets below and silently vanish from the
        # chart — the columns would then sum to less than the attempt count,
        # the same failure mode the half-open-range fix above already solved
        # for the 20/40/60/80 boundaries.
        #
        # Emitted ONLY when something actually scored below zero. Negative
        # marking is mock-only, so an unconditional bucket would put a
        # permanently-empty "Below 0" column on every practice quiz's chart.
        # Note this DOES shift the index of every later bucket when present —
        # safe today because QuizAnalytics.jsx keys off each entry's `range`
        # label rather than its position, but a positional consumer would
        # break, so keep reading this list by label.
        below_zero = sum(1 for p in pct_scores if p < 0)
        score_distribution = (
            [{"range": "Below 0", "count": below_zero}] if below_zero else []
        )
        score_distribution += [
            {"range": label, "count": sum(1 for p in pct_scores if lo <= p < hi)}
            for label, lo, hi in buckets
        ]
        # Top bucket is closed at both ends, and also absorbs any >100%
        # outlier produced by a total_marks edit made after an attempt was
        # scored — otherwise that attempt would fall out of the chart too.
        score_distribution.append(
            {"range": "80–100", "count": sum(1 for p in pct_scores if p >= 80)}
        )

        not_attempted_ids = enrolled_profile_ids - attempted_profile_ids
        not_attempted = []
        if not_attempted_ids:
            from accounts.models import LearnerProfile
            for lp in LearnerProfile.objects.filter(id__in=not_attempted_ids):
                name = (lp.full_name or "").strip() or (lp.display_name or "").strip() or "Student"
                not_attempted.append({"id": lp.id, "name": name})

        return Response({
            "title": quiz.title,
            "attempted_count": attempted_count,
            "total_students": total_students,
            "class_average": class_average,
            "median": median,
            "avg_time_seconds": avg_time_seconds,
            "time_limit_minutes": quiz.time_limit_minutes,
            "items": items,
            "score_distribution": score_distribution,
            "not_attempted": not_attempted,
        })


class TeacherQuizRemindView(APIView):
    """
    POST /teacher/quizzes/:pk/remind/

    Nudges every enrolled learner who hasn't submitted an attempt yet via
    the standard notification pipeline (see notifications/policy.py's
    "quiz.reminder" entry).
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def post(self, request, pk):
        require_teacher_context(request)

        quiz = get_object_or_404(
            Quiz.objects.select_related("subject", "subject__course__board"), pk=pk
        )

        if not teaches_subject(request.user, quiz.subject):
            raise PermissionDenied("Not assigned to this subject.")

        # A draft quiz is invisible to students; reminding them about it
        # sends a notification that opens onto nothing.
        if not quiz.is_assigned:
            raise ValidationError(
                "Assign this quiz to students before sending a reminder.")

        # One reminder per quiz per hour. Every press notifies every
        # non-attempter, and the button sits on a screen teachers revisit.
        from django.core.cache import cache
        cooldown_key = f"quiz-remind:{quiz.pk}"
        if not cache.add(cooldown_key, 1, timeout=3600):
            return Response(
                {"detail": "A reminder for this quiz was sent within the "
                           "last hour. Try again later.", "count": 0},
                status=status.HTTP_429_TOO_MANY_REQUESTS)

        enrolled_profile_ids = _quiz_audience_profile_ids(quiz)
        submitted_attempts = list(
            QuizAttempt.objects.filter(quiz=quiz, status=QuizAttempt.STATUS_SUBMITTED)
            .select_related("student")
        )
        attempted_profile_ids = _attempted_profile_ids(submitted_attempts)
        not_attempted_ids = enrolled_profile_ids - attempted_profile_ids
        if not not_attempted_ids:
            return Response({"detail": "Everyone has already attempted this quiz.", "count": 0})

        from accounts.models import LearnerProfile
        from notifications.services import notify

        profiles = list(
            LearnerProfile.objects.filter(id__in=not_attempted_ids).select_related("account")
        )
        sent = 0
        for lp in profiles:
            if not lp.account:
                continue
            notify(
                recipient=lp.account,
                verb="quiz.reminder",
                title=f'Reminder: "{quiz.title}" is still pending',
                body=f"Your teacher sent a reminder to complete this {quiz.get_quiz_type_display().lower()}.",
                actor=request.user,
                link_url=f"/subjects/quiz/{quiz.subject_id}",
                learner_profile=lp,
                # Without this, a multi-child account's reminder about one
                # sibling's pending quiz leaked onto every other sibling's
                # dashboard too (same M2/Phase 3 §18 profile-isolation gap
                # as notifications/tasks.py's _remind()).
                audience_identity=f"L:{lp.id}",
            )
            sent += 1

        return Response({"detail": f"Reminder sent to {sent} student(s).", "count": sent})


class TeacherGenerateAIQuestionsView(APIView):
    """
    POST /teacher/quizzes/generate-ai   { topic, difficulty, count }

    Drafts MCQs via OpenAI and returns them to the client only — nothing is
    written to the DB here, so every AI-drafted question still goes through
    the normal builder-review + admin-approval path before it can reach a
    student. Requires OPENAI_API_KEY to be set in the environment.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "quiz_ai_generate"

    def post(self, request):
        require_teacher_context(request)

        topic = (request.data.get("topic") or "").strip()
        if not topic:
            raise ValidationError("topic is required.")
        difficulty = (request.data.get("difficulty") or "Mixed").strip()
        try:
            count = max(1, min(10, int(request.data.get("count") or 3)))
        except (TypeError, ValueError):
            count = 3

        # CLAUDE.md non-negotiable #7: the AI path is GATED, never removed,
        # and the gate has to live here — hiding the button alone left the
        # endpoint callable with the flag off.
        from global_settings.models import GlobalSettings
        if not GlobalSettings.load().ai_question_drafting_enabled:
            raise PermissionDenied(
                "Drafting questions with AI is turned off by the admin.")

        api_key = getattr(settings, "OPENAI_API_KEY", "") or ""
        if not api_key:
            # A readable 503, not the 500 a bare RuntimeError produced.
            return Response(
                {"detail": "AI drafting is not set up on this server yet."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE)

        schema = {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "topic": {"type": "string"},
                            "difficulty": {"type": "string", "enum": ["easy", "medium", "hard"]},
                            "marks": {"type": "integer"},
                            "explanation": {"type": "string"},
                            "choices": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "text": {"type": "string"},
                                        "is_correct": {"type": "boolean"},
                                    },
                                    "required": ["text", "is_correct"],
                                    "additionalProperties": False,
                                },
                                "minItems": 4,
                                "maxItems": 4,
                            },
                        },
                        "required": ["text", "topic", "difficulty", "marks", "explanation", "choices"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["questions"],
            "additionalProperties": False,
        }

        prompt = (
            f'Write {count} multiple-choice quiz question(s) on the topic "{topic}" '
            f"at {difficulty} difficulty. Each question needs exactly 4 answer "
            f"choices with exactly one marked is_correct=true, a short explanation "
            f"of the correct answer, a 1-3 word topic tag, and marks=2. Keep "
            f"questions unambiguous and distractors plausible."
        )

        try:
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "gpt-4o",
                    "messages": [
                        {"role": "system", "content": "You are a precise quiz-question writer for a school exam platform."},
                        {"role": "user", "content": prompt},
                    ],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "quiz_questions", "schema": schema, "strict": True},
                    },
                },
                timeout=30,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            drafted = json.loads(content)["questions"]
        except Exception:
            logger.exception("Quiz AI generation failed")
            raise ValidationError("AI generation failed. Try again or add questions manually.")

        return Response({"questions": drafted})


# =====================================================
# Teacher question bank
# =====================================================

class BankQuestionPagination(PageNumberPagination):
    """Shared by both question-bank list endpoints (teacher bank + admin
    review queue).

    Pagination here is OPT-IN, not the DEFAULT_PAGINATION_CLASS treatment.
    `list()` on both views below only calls `self.paginate_queryset()` when
    the request actually sent `page` or `page_size` — DRF's own
    `paginate_queryset()` defaults to page=1 even with neither param present,
    which would silently truncate every existing caller's response the day
    this class was attached.

    QuizBank.jsx and QuizBuilder.jsx's bank-picker drawer (which fetches
    scope=mine and scope=school in parallel) and QuestionReviewQueue.jsx via
    `getReviewQueue` all predate this and send neither param, so they keep
    getting exactly today's shape — bare array for the teacher bank,
    `{results, counts, contributing_teachers}` for the admin queue — with no
    frontend change required in this task. A caller opts in simply by adding
    `?page=1` (or `?page_size=`), which is also how a client requests more
    than one page at once, matching the `fetchAllPages` helper already used
    against `AdminPagination` in Admin-dashboard's `api/admin.js`.
    """
    page_size = 50
    page_size_query_param = "page_size"
    # Prod's review queue is already at 514 suggested rows; a client cannot
    # ask for "everything" through page_size once this cap exists.
    max_page_size = 200


class TeacherQuestionBankView(generics.ListAPIView):
    """
    GET /teacher/question-bank/?scope=mine|school&subject=<id>&topic=&difficulty=&state=&search=

      - scope=mine   → EVERY question on the requesting teacher's own
                       quizzes, regardless of quiz.review_status and
                       regardless of bank_state. Ownership, not admin
                       approval, is what makes a question "yours" (Phase 2 —
                       before this, a teacher's own questions only showed up
                       in their own bank once an admin approved the quiz,
                       which is the exact ownership inversion this refactor
                       removes; see quizzes/visibility.py for the parallel
                       fix already done for quiz-level visibility).
      - scope=school → questions from OTHER teachers assigned to the same
                       subject(s) as the requester, gated on
                       bank_state="accepted" — i.e. the shared ShikshaCom
                       bank an admin has actually curated, not merely "on an
                       approved quiz" (a question can sit on an approved quiz
                       and still be bank_state="private").

    `state=` additionally narrows either scope to one of the four
    `Question.BANK_STATE_*` values, for the T3 state-chip filter row.
    """
    serializer_class = BankQuestionSerializer
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]
    pagination_class = BankQuestionPagination

    def get_queryset(self):
        user = self.request.user
        scope = self.request.query_params.get("scope", "mine")
        subject_id = self.request.query_params.get("subject")
        topic = self.request.query_params.get("topic", "").strip()
        difficulty = self.request.query_params.get("difficulty", "").strip()
        state = self.request.query_params.get("state", "").strip()
        search = self.request.query_params.get("search", "").strip()

        assigned_subject_ids = TeachingAssignment.objects.filter(
            teacher=user, is_active=True
        ).values_list("subject_id", flat=True).distinct()

        qs = (
            Question.objects
            .select_related("quiz", "quiz__subject", "quiz__created_by")
            # "tags" is prefetched, not walked lazily. BankQuestionSerializer
            # renders each question's tags, so without this every row costs an
            # extra query — which TeacherBankT3RowDataTest asserts against by
            # counting queries, and it caught exactly this regression.
            .prefetch_related("choices", "tags")
        )

        if scope == "school":
            qs = qs.filter(
                quiz__subject_id__in=assigned_subject_ids,
                bank_state=Question.BANK_STATE_ACCEPTED,
            ).exclude(quiz__created_by=user)
        else:
            qs = qs.filter(quiz__created_by=user)

        if subject_id:
            qs = qs.filter(quiz__subject_id=subject_id)
        else:
            # Never leak questions from subjects the teacher isn't assigned to.
            qs = qs.filter(quiz__subject_id__in=assigned_subject_ids)

        if topic:
            qs = qs.filter(topic__icontains=topic)
        if difficulty:
            qs = qs.filter(difficulty=difficulty)
        if state:
            qs = qs.filter(bank_state=state)
        if search:
            qs = qs.filter(Q(text__icontains=search) | Q(topic__icontains=search))

        return qs.order_by("-created_at")

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["chapter_tags_by_quiz"] = self._chapter_tags_by_quiz
        return ctx

    _chapter_tags_by_quiz = None

    def list(self, request, *args, **kwargs):
        # T3 shows each question's chapter. That lives on the QUIZ (Phase 3 put
        # chapter tagging there, not on Question), so resolve it once for the
        # whole PAGE rather than per row — a 142-question bank would otherwise
        # be 142 extra queries. See BankQuestionPagination's docstring for why
        # this only paginates when the caller asks: opt-in via `page`/
        # `page_size`, so an old caller (neither param) still gets today's
        # bare array over the WHOLE filtered queryset, unpaginated.
        queryset = self.filter_queryset(self.get_queryset())
        opted_in = "page" in request.query_params or "page_size" in request.query_params
        rows = list(self.paginate_queryset(queryset)) if opted_in else list(queryset)
        # `if q.quiz_id` drops standalone bank questions (Question.quiz is
        # nullable as of the public Quiz Hub work). They cannot reach here
        # today — every scope above is subject-scoped through the quiz, which
        # a NULL quiz never matches — but this map feeds attach_chapter_tags()
        # and a single None in it raises. Cheap guard against a future filter
        # change turning a deliberate exclusion into a 500.
        quizzes = {q.quiz_id: q.quiz for q in rows if q.quiz_id}
        attach_chapter_tags(list(quizzes.values()))
        self._chapter_tags_by_quiz = {
            qid: serialize_tags(quiz) for qid, quiz in quizzes.items()
        }
        data = self.get_serializer(rows, many=True).data
        if opted_in:
            return self.get_paginated_response(data)
        return Response(data)


class TeacherBankStatusView(APIView):
    """
    GET   /teacher/bank-status/   T4's payload
    PATCH /teacher/bank-status/   { auto_suggest_questions: bool }

    The four state counts come from the same aggregate as the summary
    endpoint. What T4 adds is the teacher-level auto-suggest default and the
    most recent admin note, so "2 questions need changes" is not a dead end —
    the teacher can read what was actually asked and jump straight to them.

    `auto_suggest_questions` is the DEFAULT applied to newly written
    questions. Toggling it deliberately does NOT rewrite existing rows: doing
    so would let one switch silently un-suggest work an admin had already
    accepted, or wipe a changes-requested conversation. Per-question control
    lives in the builder.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]

    def _profile(self, request):
        profile = getattr(request.user, "teacher_profile", None)
        if profile is None:
            raise PermissionDenied("No teaching profile on this account.")
        return profile

    def get(self, request):
        mine = Question.objects.filter(quiz__created_by=request.user)
        rows = mine.values("bank_state").annotate(n=Count("id"))
        by_state = {r["bank_state"]: r["n"] for r in rows}

        latest = (
            mine.filter(bank_state=Question.BANK_STATE_CHANGES_REQUESTED)
            .exclude(bank_feedback="")
            .order_by("-bank_reviewed_at", "-created_at")
            .first()
        )

        return Response({
            "auto_suggest_questions": self._profile(request).auto_suggest_questions,
            "accepted": by_state.get(Question.BANK_STATE_ACCEPTED, 0),
            "suggested": by_state.get(Question.BANK_STATE_SUGGESTED, 0),
            "changes_requested": by_state.get(
                Question.BANK_STATE_CHANGES_REQUESTED, 0),
            "private": by_state.get(Question.BANK_STATE_PRIVATE, 0),
            "latest_note": None if latest is None else {
                "question_id": str(latest.id),
                "question_text": latest.text,
                "feedback": latest.bank_feedback,
                "reviewed_at": latest.bank_reviewed_at,
            },
        })

    def patch(self, request):
        value = request.data.get("auto_suggest_questions")
        if not isinstance(value, bool):
            raise ValidationError(
                {"auto_suggest_questions": "Must be true or false."})
        profile = self._profile(request)
        profile.auto_suggest_questions = value
        profile.save(update_fields=["auto_suggest_questions"])
        return Response({"auto_suggest_questions": value})


class TeacherBankFiltersView(APIView):
    """
    GET /teacher/question-bank/filters/

    Distinct topics + subjects available to the requesting teacher, for
    populating the bank's filter dropdowns (independent of pagination).
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request):
        user = request.user
        require_teacher_context(request)

        assigned_subject_ids = TeachingAssignment.objects.filter(
            teacher=user, is_active=True
        ).values_list("subject_id", flat=True).distinct()

        topics = (
            Question.objects
            .filter(quiz__subject_id__in=assigned_subject_ids)
            # Same ownership fix as TeacherQuestionBankView: topics must come
            # from questions the teacher can actually pull into the bank —
            # everything they wrote themselves (any bank_state), plus
            # anyone's already-accepted questions (the "school" scope) — not
            # gated on quiz__review_status, which is informational-only.
            .filter(Q(quiz__created_by=user) | Q(bank_state=Question.BANK_STATE_ACCEPTED))
            .exclude(topic="")
            .values_list("topic", flat=True)
            .distinct()
            .order_by("topic")
        )

        subjects = (
            Subject.objects
            .filter(id__in=assigned_subject_ids)
            .select_related("course__board")
            .order_by("name")
        )
        subjects = [
            {
                "id": s.id,
                "name": s.name,
                "course_title": s.course.title if s.course_id else "",
                "board_name": board_name_via(s, "course"),
            }
            for s in subjects
        ]

        return Response({
            "topics": list(topics),
            "subjects": subjects,
            "difficulties": [c[0] for c in Question.DIFFICULTY_CHOICES],
        })


class TeacherBankSummaryView(APIView):
    """
    GET /teacher/question-bank/summary/

    Counts, by bank_state, over EVERY question the requesting teacher has
    ever written (`quiz__created_by=user`) — never another teacher's. One
    aggregate query (values().annotate(Count)) rather than four separate
    .count() calls, since T3's stat cards, T4's state rows and Phase 6's nav
    pill (`suggested + changes_requested`) all need this on every page load.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified, IsTeacherContext]

    def get(self, request):
        rows = (
            Question.objects
            .filter(quiz__created_by=request.user)
            .values("bank_state")
            .annotate(n=Count("id"))
        )
        by_state = {row["bank_state"]: row["n"] for row in rows}

        accepted = by_state.get(Question.BANK_STATE_ACCEPTED, 0)
        suggested = by_state.get(Question.BANK_STATE_SUGGESTED, 0)
        changes_requested = by_state.get(Question.BANK_STATE_CHANGES_REQUESTED, 0)
        private = by_state.get(Question.BANK_STATE_PRIVATE, 0)

        return Response({
            "total": accepted + suggested + changes_requested + private,
            "accepted": accepted,
            "suggested": suggested,
            "changes_requested": changes_requested,
            "private": private,
        })


class TeacherQuestionBankStateView(APIView):
    """PATCH /teacher/questions/:pk/bank/   {suggest_to_bank: bool}

    The teacher's opt-in/out lever for the shared ShikshaCom bank (README
    "Interactions & behaviour" — optimistic on the client, revert+toast on
    failure). Ownership check follows the same pattern
    TeacherQuizAssignView established for Phase 1: get-or-404, then 403 if
    this teacher didn't write it — via `quiz__created_by`, since Question has
    no `created_by` of its own.

    Turning suggest_to_bank off always moves the question to "private",
    including one an admin had already accepted — see Question.save()'s
    docstring for why that direction is unconditional while the reverse
    (turning it back on) never clobbers an existing admin decision.
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def patch(self, request, pk):
        require_teacher_context(request)

        question = get_object_or_404(
            Question.objects.select_related("quiz", "quiz__subject"), pk=pk,
        )
        if question.quiz.created_by != request.user:
            raise PermissionDenied("You did not write this question.")

        serializer = QuestionBankStateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        question.suggest_to_bank = serializer.validated_data["suggest_to_bank"]
        question.save()

        return Response(
            BankQuestionSerializer(question, context={"request": request}).data
        )


# =====================================================
# ADMIN — academy quiz verification
# =====================================================

class AdminQuizListView(generics.ListAPIView):
    """
    GET /quizzes/admin/?status=pending|approved|rejected|draft&subject=<id>&search=

    Lists every quiz on the platform (the admin panel's "Academy Quizzes"
    section) so admins can find and verify submissions regardless of which
    teacher or subject they belong to.
    """
    serializer_class = AdminQuizListSerializer
    permission_classes = [IsAuthenticated, IsAdmin]

    def get_queryset(self):
        status_filter = self.request.query_params.get("status", "").strip()
        subject_id = self.request.query_params.get("subject", "").strip()
        search = self.request.query_params.get("search", "").strip()

        qs = (
            Quiz.objects
            .select_related("subject", "subject__course__board", "created_by")
            .annotate(
                questions_count=Count("questions", distinct=True),
                attempts_count=Count("attempts", distinct=True),
            )
        )

        if status_filter:
            qs = qs.filter(review_status=status_filter)
        if subject_id:
            qs = qs.filter(subject_id=subject_id)
        if search:
            qs = qs.filter(
                Q(title__icontains=search)
                | Q(created_by__email__icontains=search)
                | Q(subject__name__icontains=search)
            )

        return qs.order_by(
            models.Case(
                models.When(review_status=Quiz.REVIEW_PENDING, then=0),
                models.When(review_status=Quiz.REVIEW_DRAFT, then=2),
                default=1,
                output_field=models.IntegerField(),
            ),
            "-created_at",
        )


class AdminQuizDetailView(APIView):
    """GET /quizzes/admin/:pk/ — full quiz + questions for admin review."""
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request, pk):
        quiz = get_object_or_404(
            Quiz.objects
            .select_related("subject", "subject__course__board", "created_by", "reviewed_by")
            .prefetch_related("questions__choices"),
            pk=pk,
        )
        return Response(AdminQuizDetailSerializer(quiz).data)


class AdminQuestionBankQueueView(generics.ListAPIView):
    """
    GET /quizzes/admin/question-bank/queue/?state=&subject=&search=

    A1's review queue: every question teachers have OFFERED to the shared
    ShikshaCom bank. Defaults to `suggested` — the ones actually waiting on an
    admin — because that is the whole job of the screen.

    Deliberately never returns `private` questions. A teacher who kept a
    question to their own class has not asked anyone to look at it, and
    surfacing it here would leak work they explicitly opted out of sharing.
    """
    serializer_class = BankQuestionSerializer
    permission_classes = [IsAuthenticated, IsAdmin]
    pagination_class = BankQuestionPagination

    def get_queryset(self):
        state = self.request.query_params.get("state", Question.BANK_STATE_SUGGESTED)
        subject_id = self.request.query_params.get("subject")
        search = self.request.query_params.get("search", "").strip()

        qs = (
            Question.objects
            .exclude(bank_state=Question.BANK_STATE_PRIVATE)
            # Note: quiz__isnull=False keeps this queue what its name says: the
            # things TEACHERS have suggested. Question.quiz became nullable
            # for the public Quiz Hub, and a standalone bank question defaults
            # to bank_state="suggested" like any other (the save() invariant
            # normalises it), so without this filter every admin-authored and
            # every bulk-imported question would land in the teachers' review
            # queue — thousands of rows burying the handful a teacher is
            # actually waiting on an answer about.
            #
            # Standalone questions are curated on their own admin screen
            # instead. This queue is unchanged from before the hub work.
            .filter(quiz__isnull=False)
            .select_related("quiz", "quiz__subject", "quiz__created_by")
            .prefetch_related("choices", "tags")
        )
        if state:
            qs = qs.filter(bank_state=state)
        if subject_id:
            qs = qs.filter(quiz__subject_id=subject_id)
        if search:
            qs = qs.filter(Q(text__icontains=search) | Q(topic__icontains=search))
        return qs.order_by("created_at")

    _chapter_tags_by_quiz = None

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["chapter_tags_by_quiz"] = self._chapter_tags_by_quiz
        return ctx

    def list(self, request, *args, **kwargs):
        # Pagination is opt-in (see BankQuestionPagination's docstring): a
        # request with neither `page` nor `page_size` gets today's exact
        # shape — `results` over the WHOLE filtered queryset, no `count`/
        # `next`/`previous` — because QuestionReviewQueue.jsx's
        # `getReviewQueue` sends neither and is not being touched in this
        # task. Opting in only changes what `rows`/`results` cover; the
        # `counts`/`contributing_teachers` aggregates below are computed
        # from the database directly, never from `rows`, so they describe
        # the whole filtered bank either way and are never paginated away.
        queryset = self.filter_queryset(self.get_queryset())
        opted_in = "page" in request.query_params or "page_size" in request.query_params
        rows = list(self.paginate_queryset(queryset)) if opted_in else list(queryset)
        # `if q.quiz_id` — get_queryset() already excludes NULL-quiz rows, so
        # this is belt-and-braces: one None in this map makes
        # attach_chapter_tags() raise.
        quizzes = {q.quiz_id: q.quiz for q in rows if q.quiz_id}
        attach_chapter_tags(list(quizzes.values()))
        self._chapter_tags_by_quiz = {
            qid: serialize_tags(quiz) for qid, quiz in quizzes.items()
        }
        # Note: The aggregates must carry the same quiz__isnull=False as the list.
        # Without it the stat tiles count standalone bank questions that the
        # list below deliberately excludes, so the screen reads "1,847
        # waiting" above a queue showing 12 — and an admin reasonably concludes
        # the queue is broken and starts looking for a bug that isn't there.
        # A count that disagrees with the list it sits on top of is worse than
        # no count.
        #
        # This also must NOT be derived from `rows`: `rows` is one PAGE once
        # pagination is opted into, and the whole point of `counts` is that it
        # describes the entire filtered set, not whatever page happens to be
        # on screen. So it stays its own query against the database, exactly
        # as before pagination existed.
        counts = (
            Question.objects
            .exclude(bank_state=Question.BANK_STATE_PRIVATE)
            .filter(quiz__isnull=False)
            .values("bank_state").annotate(n=Count("id"))
        )
        by_state = {c["bank_state"]: c["n"] for c in counts}
        envelope = {
            "results": self.get_serializer(rows, many=True).data,
            "counts": {
                "suggested": by_state.get(Question.BANK_STATE_SUGGESTED, 0),
                "accepted": by_state.get(Question.BANK_STATE_ACCEPTED, 0),
                "changes_requested": by_state.get(
                    Question.BANK_STATE_CHANGES_REQUESTED, 0),
            },
            "contributing_teachers": (
                Question.objects
                .filter(bank_state=Question.BANK_STATE_SUGGESTED)
                # Same filter again, and for a second reason: a standalone
                # question has no quiz and therefore no quiz__created_by, so
                # it contributes a NULL that .distinct() counts as one more
                # "teacher" — silently inflating the headline by one.
                .filter(quiz__isnull=False)
                .values("quiz__created_by").distinct().count()
            ),
        }
        if opted_in:
            # get_paginated_response() builds {count, next, previous,
            # results} from the page just pulled; splice counts/
            # contributing_teachers into that envelope rather than the other
            # way round, so `next`/`previous` still carry the right
            # query-string page numbers.
            paginated = self.get_paginated_response(envelope["results"])
            paginated.data["counts"] = envelope["counts"]
            paginated.data["contributing_teachers"] = envelope["contributing_teachers"]
            return paginated
        return Response(envelope)


def _apply_bank_review(question, *, action, feedback, admin,
                       map_to_chapter_id=None, promote_chapter=False):
    """One question's review decision. Shared by the single and bulk endpoints
    so they can never drift apart.

    Chapter mapping is part of the decision, not a separate step: the common
    reason to reject a question is that it is filed under a chapter the
    teacher invented, and forcing the admin to fix that elsewhere is how it
    stops happening.
    """
    from courses.models import Chapter
    from courses.chapter_tags import set_tags, tags_for

    if (map_to_chapter_id or promote_chapter) and question.quiz_id is None:
        # A standalone bank question has no quiz and so no chapter tags to
        # remap — this used to 500 on `question.quiz.subject`.
        raise ValidationError(
            {"map_to_chapter_id": "This question is not part of a teacher's "
                                  "quiz, so it has no chapter to map."})

    if map_to_chapter_id:
        chapter = Chapter.objects.filter(
            id=map_to_chapter_id, subject=question.quiz.subject).first()
        if chapter is None:
            raise ValidationError(
                {"map_to_chapter_id": "Not a chapter of this question's subject."})
        set_tags(question.quiz, [(chapter, "", 0)])
    elif promote_chapter:
        # Accept the teacher's own chapter into the syllabus rather than
        # remapping away from it — `promoted_at` is what makes it visible to
        # every other teacher of the subject.
        for tag in tags_for(question.quiz):
            if tag.chapter and tag.chapter.is_custom and not tag.chapter.promoted_at:
                tag.chapter.promoted_at = timezone.now()
                tag.chapter.save(update_fields=["promoted_at"])

    if action == "accept":
        question.bank_state = Question.BANK_STATE_ACCEPTED
        question.bank_feedback = ""
    else:
        question.bank_state = Question.BANK_STATE_CHANGES_REQUESTED
        question.bank_feedback = feedback

    question.bank_reviewed_by = admin
    question.bank_reviewed_at = timezone.now()
    # save(), not update(): Question.save() is what keeps
    # suggest_to_bank/bank_state coherent, and it deliberately does NOT
    # clobber an accept/changes-requested decision on a later teacher edit.
    question.save(update_fields=[
        "bank_state", "bank_feedback", "bank_reviewed_by", "bank_reviewed_at",
    ])
    return question


class AdminQuestionReviewView(APIView):
    """
    PATCH /quizzes/admin/question-bank/:pk/review/
        { action: "accept"|"request_changes", feedback?, map_to_chapter_id?,
          promote_chapter? }

    Requesting changes REQUIRES feedback. "An admin asked for changes" with
    no words attached is a dead end for the teacher — T3 renders the note on
    the question itself, and there has to be a note to render.
    """
    permission_classes = [IsAuthenticated, IsAdmin]

    @transaction.atomic
    def patch(self, request, pk):
        # Atomic: tag writes and the save must land together or not at all.
        question = get_object_or_404(
            Question.objects.select_related("quiz", "quiz__subject"), pk=pk)

        action = request.data.get("action")
        if action not in ("accept", "request_changes"):
            raise ValidationError(
                {"action": 'Must be "accept" or "request_changes".'})

        feedback = (request.data.get("feedback") or "").strip()
        if action == "request_changes" and not feedback:
            raise ValidationError(
                {"feedback": "Say what needs changing — the teacher sees this."})

        _apply_bank_review(
            question, action=action, feedback=feedback, admin=request.user,
            map_to_chapter_id=request.data.get("map_to_chapter_id"),
            promote_chapter=bool(request.data.get("promote_chapter")),
        )
        return Response(BankQuestionSerializer(question).data)


class AdminQuestionBulkReviewView(APIView):
    """
    POST /quizzes/admin/question-bank/bulk-review/
        { question_ids: [...], action, feedback? }

    A1's "Accept all 9 from R. Kulkarni". All-or-nothing in one transaction:
    a half-applied bulk accept would leave the admin with no way to tell which
    half landed.
    """
    permission_classes = [IsAuthenticated, IsAdmin]

    def post(self, request):
        ids = request.data.get("question_ids") or []
        if not isinstance(ids, list) or not ids:
            raise ValidationError({"question_ids": "Give at least one question."})

        action = request.data.get("action")
        if action not in ("accept", "request_changes"):
            raise ValidationError(
                {"action": 'Must be "accept" or "request_changes".'})

        feedback = (request.data.get("feedback") or "").strip()
        if action == "request_changes" and not feedback:
            raise ValidationError(
                {"feedback": "Say what needs changing — the teacher sees this."})

        questions = list(
            Question.objects.select_related("quiz", "quiz__subject")
            .filter(id__in=ids)
        )
        missing = set(map(str, ids)) - {str(q.id) for q in questions}
        if missing:
            raise ValidationError(
                {"question_ids": f"Unknown question(s): {sorted(missing)}"})

        with transaction.atomic():
            for q in questions:
                _apply_bank_review(
                    q, action=action, feedback=feedback, admin=request.user)

        return Response({"updated": len(questions), "action": action})


class AdminQuizReviewView(APIView):
    """
    POST /quizzes/admin/:pk/review/   { action: "approve"|"reject", reason }

    Approving publishes the quiz to students immediately. Rejecting sends
    it back to the teacher (with the reason) as an editable draft.
    """
    permission_classes = [IsAuthenticated, IsAdmin]

    def post(self, request, pk):
        quiz = get_object_or_404(Quiz, pk=pk)

        serializer = AdminQuizReviewActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        reason = serializer.validated_data.get("reason", "")

        if quiz.review_status != Quiz.REVIEW_PENDING:
            raise ValidationError(
                "Only quizzes awaiting review can be approved or rejected."
            )

        quiz.reviewed_by = request.user
        quiz.reviewed_at = timezone.now()

        # No is_published write any more (Phase 10 dropped the column).
        # Admin review has not gated student visibility since Phase 1 — a
        # teacher assigning their own quiz is what makes it visible, and
        # `is_assigned` carries that. Approving/rejecting only records the
        # ShikshaCom-bank verdict, which is what review_status is for.
        if action == AdminQuizReviewActionSerializer.ACTION_APPROVE:
            quiz.review_status = Quiz.REVIEW_APPROVED
            quiz.review_note = reason
        else:
            quiz.review_status = Quiz.REVIEW_REJECTED
            quiz.review_note = reason
            # Product decision 2026-12-09: a rejected quiz comes down. The
            # teacher gets it back as an editable draft (REJECTED is
            # editable) and must re-assign it to make it live again.
            # Attempts already made are kept. False→True is the only
            # transition the post_save notifier reacts to, so this notifies
            # no one.
            quiz.is_assigned = False

        quiz.save(update_fields=[
            "review_status", "review_note", "reviewed_by", "reviewed_at",
            "is_assigned",
        ])

        return Response(AdminQuizDetailSerializer(quiz).data)


# =====================================================
# ADMIN — standalone bank questions (design_handoff_public_quiz_hub)
# =====================================================
#
# Every view below shares the same three-entry permission_classes, in THIS
# order, deliberately:
#
#   [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]
#
# DRF's check_permissions() evaluates permission classes in list order and
# stops at the first one that fails, so a non-admin caller is rejected by
# IsAdmin with an ordinary 403 and NEVER reaches IsPublicQuizHubEnabled —
# which raises its own 503 rather than returning False (see
# quizzes/permissions.py). Putting the flag check last is what keeps "you're
# not allowed here" (403) and "this isn't live yet" (503) from ever being
# confused for each other in a test or in the admin UI.

class AdminBankQuestionListCreateView(generics.ListCreateAPIView):
    """
    GET  /quizzes/admin/bank/  — list standalone bank questions (quiz=None).
        Filters: ?search=, ?subject=<tag id>, ?exam=<tag id>, ?difficulty=,
        ?year=, ?state=<bank_state>, ?untagged=1.
    POST /quizzes/admin/bank/  — author (or import) one.

    Paginated by DEFAULT — unlike BankQuestionPagination's other two callers
    (TeacherQuestionBankView, AdminQuestionBankQueueView), which keep
    pagination opt-in purely for backward compatibility with frontends that
    predate it (see that class's docstring). This endpoint is brand new, so
    there is no existing caller whose response shape would break, and §2.5 of
    the handoff is explicit that an unpaginated bank list is "fatal... at the
    tens of thousands this page implies" — which is exactly the scale a
    previous-year-paper importer will produce. So this one just uses DRF's
    normal pagination behaviour (`self.paginate_queryset()` unconditionally),
    no opt-in dance required.
    """
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]
    pagination_class = BankQuestionPagination

    def get_serializer_class(self):
        # Write serializer in (POST), read serializer out (GET) — see
        # AdminBankQuestionWriteSerializer's docstring for why the two
        # shapes are deliberately different.
        if self.request.method == "POST":
            return AdminBankQuestionWriteSerializer
        return BankQuestionSerializer

    def get_queryset(self):
        qs = (
            Question.objects
            # Standalone bank questions ONLY. A question still attached to a
            # teacher's quiz belongs to the existing teacher/admin review
            # screens (TeacherQuestionBankView, AdminQuestionBankQueueView) —
            # this screen is for questions with nowhere else to be curated.
            .filter(quiz__isnull=True)
            .prefetch_related("choices", "tags")
        )
        search = self.request.query_params.get("search", "").strip()
        subject_id = self.request.query_params.get("subject", "").strip()
        exam_id = self.request.query_params.get("exam", "").strip()
        difficulty = self.request.query_params.get("difficulty", "").strip()
        year = self.request.query_params.get("year", "").strip()
        state = self.request.query_params.get("state", "").strip()
        untagged = self.request.query_params.get("untagged", "").strip()
        flagged = self.request.query_params.get("flagged", "").strip()

        if search:
            qs = qs.filter(Q(text__icontains=search) | Q(topic__icontains=search))
        if subject_id:
            # kind=subject required too, not just the tag id, so a caller
            # can't accidentally scope the "subject" filter with an exam or
            # topic tag's id and get a silently-wrong-but-200 result.
            qs = qs.filter(tags__id=subject_id, tags__kind=QuestionTag.KIND_SUBJECT)
        if exam_id:
            qs = qs.filter(tags__id=exam_id, tags__kind=QuestionTag.KIND_EXAM)
        if difficulty:
            qs = qs.filter(difficulty=difficulty)
        if year:
            try:
                qs = qs.filter(year=int(year))
            except ValueError:
                raise ValidationError({"year": "Must be a whole number."})
        if state:
            qs = qs.filter(bank_state=state)
        if untagged == "1":
            # The importer will create thousands of untagged rows; this is
            # how an admin finds them to classify in bulk.
            qs = qs.filter(tags__isnull=True)
        if flagged == "1":
            # The importer stamps bank_feedback on rows whose source
            # explanation names a different option than the one marked
            # correct — ~35% of them are genuinely wrong against a ~5% base
            # rate (see import_question_bank's
            # answer_contradicts_explanation). This is the "read these
            # first" queue, and without it that warning is written where
            # nothing can find it.
            qs = qs.exclude(bank_feedback="")
        elif flagged == "0":
            qs = qs.filter(bank_feedback="")

        # .distinct(): filtering on `tags__...` joins the M2M through table,
        # which can multiply a row once per matching tag without this.
        return qs.distinct().order_by("-created_at")

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        question = serializer.save()
        # Read serializer out, per this section's convention — richer shape
        # (tags as {id,kind,label,slug}, quiz_id/subject_id defaulted to None
        # rather than raising on the NULL quiz) than the write serializer's
        # own representation would give back.
        return Response(
            BankQuestionSerializer(question).data, status=status.HTTP_201_CREATED)


class AdminBankQuestionSummaryView(APIView):
    """
    GET /quizzes/admin/bank/summary/ — headline counts for the bank screen.

    A SEPARATE call from the list, deliberately, and for the same reason
    Phase 1c pulled the aggregates off the other two bank endpoints: a
    screen showing one page of 50 rows must not drag a full-table scan
    behind it on every keystroke of a search box. The list paginates; this
    is fetched once per screen load.

    `publishable` is the number that actually answers "would the public hub
    have anything to show?" — it is stricter than accepted (it also needs an
    explanation and exactly one correct choice), and on the imported corpus
    it is the count that stays at 0 until somebody curates. Showing accepted
    alone would read as progress that has not happened.
    """
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]

    def get(self, request):
        standalone = Question.objects.filter(quiz__isnull=True)
        by_state = dict(
            standalone.values_list("bank_state")
            .annotate(n=Count("id"))
            .values_list("bank_state", "n")
        )
        return Response({
            "total": standalone.count(),
            "by_state": {
                state: by_state.get(state, 0)
                for state, _ in Question.BANK_STATE_CHOICES
            },
            "flagged": standalone.exclude(bank_feedback="").count(),
            "untagged": standalone.filter(tags__isnull=True).count(),
            # Scoped to standalone rows so it matches this screen, not the
            # platform-wide figure the public endpoints will serve.
            "publishable": Question.objects.publishable()
                                   .filter(quiz__isnull=True).count(),
        })


class AdminBankQuestionDetailView(APIView):
    """
    GET/PATCH/DELETE /quizzes/admin/bank/:pk/

    DELETE refuses (409) rather than cascading or archiving — see
    _bank_question_usage()'s docstring in serializers.py for why "archive"
    isn't available without a migration this task doesn't get to make.
    """
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]

    def get_object(self, pk):
        return get_object_or_404(
            Question.objects.filter(quiz__isnull=True)
            .prefetch_related("choices", "tags"),
            pk=pk,
        )

    def get(self, request, pk):
        return Response(BankQuestionSerializer(self.get_object(pk)).data)

    def patch(self, request, pk):
        question = self.get_object(pk)
        serializer = AdminBankQuestionWriteSerializer(
            question, data=request.data, partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        # Re-fetch rather than reuse `question`: .tags.set() on an instance
        # whose `tags` relation was prefetched by get_object() can leave a
        # stale prefetch cache behind, and BankQuestionSerializer's get_tags()
        # would then report the OLD tag list right after a successful PATCH.
        return Response(BankQuestionSerializer(self.get_object(pk)).data)

    def delete(self, request, pk):
        question = self.get_object(pk)
        usage = _bank_question_usage(question)
        if usage:
            return Response(
                {
                    "detail": (
                        "This question has real attempts/practice history "
                        "against it and cannot be deleted."
                    ),
                    "used_by": usage,
                },
                status=status.HTTP_409_CONFLICT,
            )
        question.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# =====================================================
# ADMIN — tag / rail taxonomy (design_handoff_public_quiz_hub)
# =====================================================

class AdminQuestionTagListCreateView(generics.ListCreateAPIView):
    """
    GET  /quizzes/admin/tags/?kind=  — list, each row carrying its own
        question_count + effective_status (see AdminQuestionTagSerializer).
    POST /quizzes/admin/tags/         — create one.
    """
    serializer_class = AdminQuestionTagSerializer
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]

    def get_queryset(self):
        qs = _tags_with_counts(QuestionTag.objects.all())
        kind = self.request.query_params.get("kind", "").strip()
        if kind:
            qs = qs.filter(kind=kind)
        return qs


class AdminQuestionTagDetailView(APIView):
    """
    GET/PATCH/DELETE /quizzes/admin/tags/:pk/

    DELETE refuses (409) rather than silently detaching — an admin deleting
    "Reasoning" while it still classifies 40 questions should see that
    number and decide, not have it vanish from those 40 questions with no
    trace. Merging (POST .../tags/merge/) is the supported way to move
    questions off a tag before removing it.
    """
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]

    def get_object(self, pk):
        return get_object_or_404(_tags_with_counts(QuestionTag.objects.all()), pk=pk)

    def get(self, request, pk):
        return Response(AdminQuestionTagSerializer(self.get_object(pk)).data)

    def patch(self, request, pk):
        tag = self.get_object(pk)
        serializer = AdminQuestionTagSerializer(tag, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(AdminQuestionTagSerializer(self.get_object(pk)).data)

    def delete(self, request, pk):
        tag = get_object_or_404(QuestionTag, pk=pk)
        count = tag.questions.count()
        # Practice sets point at tags too. `subject_tag` is PROTECT, so an
        # unused-by-questions subject tag still 500'd on delete; `exam_tag`
        # is SET_NULL, so deleting an exam tag silently widened every set
        # filtered by it to its whole subject.
        sets = list(PracticeSet.objects.filter(
            Q(subject_tag=tag) | Q(exam_tag=tag)).values_list("title", flat=True)[:6])
        if sets:
            return Response(
                {
                    "detail": (
                        "This tag is used by practice set(s): "
                        f"{', '.join(sets)}. Move those sets to another tag "
                        "first, or merge this tag into another one."
                    ),
                    "practice_sets": sets,
                    "question_count": count,
                },
                status=status.HTTP_409_CONFLICT,
            )
        if count:
            return Response(
                {
                    "detail": (
                        f"This tag is applied to {count} question(s). Remove "
                        "it from them first, or merge it into another tag."
                    ),
                    "question_count": count,
                },
                status=status.HTTP_409_CONFLICT,
            )
        tag.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminQuestionTagMergeView(APIView):
    """
    POST /quizzes/admin/tags/merge/   { source_ids: [...], target_id: ... }

    Moves every question on each source tag onto the target tag, then
    deletes the sources, all in one transaction — a merge that moved half
    the questions and then failed would leave the taxonomy in a worse state
    than either "merged" or "not merged".

    Refuses across `kind`: merging an exam tag into a subject tag (or vice
    versa) would put a question meant to answer "which subject is this?"
    onto a row meant to answer "which exam is this?", silently corrupting
    whichever rail reads it next.
    """
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]

    @transaction.atomic
    def post(self, request):
        source_ids = request.data.get("source_ids") or []
        target_id = request.data.get("target_id")
        if not isinstance(source_ids, list) or not source_ids:
            raise ValidationError({"source_ids": "Give at least one source tag."})
        if not target_id:
            raise ValidationError({"target_id": "Required."})
        if str(target_id) in {str(s) for s in source_ids}:
            raise ValidationError(
                {"target_id": "Target cannot also be one of the sources."})

        try:
            uuid.UUID(str(target_id))
            for sid in source_ids:
                uuid.UUID(str(sid))
        except (TypeError, ValueError):
            raise ValidationError({"source_ids": "Tag ids must be UUIDs."})
        target = get_object_or_404(QuestionTag, pk=target_id)
        sources = list(QuestionTag.objects.filter(id__in=source_ids))
        missing = {str(s) for s in source_ids} - {str(t.id) for t in sources}
        if missing:
            raise ValidationError({"source_ids": f"Unknown tag(s): {sorted(missing)}"})

        mismatched = [t for t in sources if t.kind != target.kind]
        if mismatched:
            raise ValidationError({
                "target_id": (
                    f"Cannot merge a {mismatched[0].get_kind_display()} tag "
                    f"into a {target.get_kind_display()} tag — kinds must match."
                ),
            })

        # Captured BEFORE the delete loop: Django resets an instance's pk to
        # None after a successful .delete() call, so building this list from
        # `sources` afterward would report every id as "None".
        source_id_strs = [str(t.id) for t in sources]

        moved = 0
        for source in sources:
            question_ids = list(source.questions.values_list("id", flat=True))
            moved += len(question_ids)
            # .add()/.delete() here touch ONLY the M2M through table
            # (quizzes_question_tags), never a Question row itself — so
            # Question.save()'s bank_state invariant is never in the blast
            # radius the way a queryset.update() on Question would put it.
            # Deleting `source` cascades its own through-table rows for free.
            target.questions.add(*question_ids)
            # Re-point practice sets BEFORE the delete: subject_tag is
            # PROTECT (the merge used to 500) and exam_tag is SET_NULL (the
            # merge used to silently drop each set's exam filter, widening a
            # published set to its whole subject).
            PracticeSet.objects.filter(subject_tag=source).update(subject_tag=target)
            PracticeSet.objects.filter(exam_tag=source).update(exam_tag=target)
            source.delete()

        return Response({
            "moved_question_refs": moved,
            "target_id": str(target.id),
            "deleted_source_ids": source_id_strs,
        })


# =====================================================
# PUBLIC — the Quiz Hub (design_handoff_public_quiz_hub Phase 5)
#
# Note: The only anonymous endpoints in this file. Everything else here requires
# a role. `permission_classes = [IsPublicQuizHubEnabled]` alone is deliberate:
# that class checks the flag and nothing else, so a signed-out visitor is
# allowed through when the Hub is on and gets a readable 503 when it is off.
# Do NOT add IsAuthenticated — the whole point is that /quiz works logged out.
#
# Everything served here goes through the *Public* serializers, which omit
# `is_correct` and `explanation`. Swapping in an admin serializer to save a
# query would hand the answer key to anyone with curl.
# =====================================================

class PublicPracticeSetListView(generics.ListAPIView):
    """
    GET /quizzes/public/sets/?subject=<slug>&exam=<slug>&difficulty=&q=&ordering=

    Published sets only. Paginated — the hub grid loads a page at a time and
    the set count is expected to grow well past one screen.

    Note: Search and sort are server-side because the list is paginated. Doing
    either in the browser would apply it to the loaded page only, so "hardest
    first" would mean "the hardest of the first 50" while looking like it
    meant the whole catalogue — wrong in a way no one would notice until
    there were more than 50 sets.
    """
    serializer_class = PracticeSetCardSerializer
    permission_classes = [IsPublicQuizHubEnabled]
    # Reuses the bank's page class (page_size 50, max 200). A plain
    # ListAPIView paginates unconditionally, unlike the two older bank
    # endpoints whose opt-in behaviour lives in their overridden list().
    pagination_class = BankQuestionPagination

    def get_queryset(self):
        qs = (PracticeSet.objects
              .filter(status=PracticeSet.STATUS_PUBLISHED)
              .select_related("subject_tag", "exam_tag")
              # distinct=True: without it a second join (none today, but the
              # filters below add them) multiplies this count. Same trap the
              # workspace CLAUDE.md documents.
              .annotate(submitted_attempts=Count(
                  "attempts",
                  filter=Q(attempts__submitted_at__isnull=False),
                  distinct=True)))
        subject = self.request.query_params.get("subject", "").strip()
        exam = self.request.query_params.get("exam", "").strip()
        difficulty = self.request.query_params.get("difficulty", "").strip()
        if subject:
            qs = qs.filter(subject_tag__slug=subject,
                           subject_tag__kind=QuestionTag.KIND_SUBJECT)
        if exam:
            qs = qs.filter(exam_tag__slug=exam,
                           exam_tag__kind=QuestionTag.KIND_EXAM)
        if difficulty:
            qs = qs.filter(difficulty=difficulty)

        search = self.request.query_params.get("q", "").strip()
        if search:
            qs = qs.filter(
                Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(subject_tag__label__icontains=search)
                | Q(exam_tag__label__icontains=search)
            )
        return self._ordered(qs)

    # Difficulty is a string column, so ordering by it alphabetically gives
    # easy → hard → medium. The rank makes "easiest first" mean what it says.
    # A set's difficulty may also be "" — a real state meaning "any
    # difficulty", not a missing value — which ranks alongside medium.
    _DIFFICULTY_RANK = Case(
        When(difficulty=Question.DIFFICULTY_EASY, then=Value(1)),
        When(difficulty=Question.DIFFICULTY_HARD, then=Value(3)),
        default=Value(2),
        output_field=IntegerField(),
    )

    def _ordered(self, qs):
        ordering = self.request.query_params.get("ordering", "").strip()
        qs = qs.annotate(difficulty_rank=self._DIFFICULTY_RANK)
        # Every branch ends in a unique tiebreak. Without one, rows that tie
        # on the sort key can come back in a different order per page and a
        # set silently appears twice across "Load more" while another never
        # appears at all.
        plans = {
            "popular": ["-submitted_attempts", "-created_at", "id"],
            "new": ["-created_at", "id"],
            "easy": ["difficulty_rank", "-submitted_attempts", "id"],
            "hard": ["-difficulty_rank", "-submitted_attempts", "id"],
            "short": ["minutes", "-submitted_attempts", "id"],
        }
        return qs.order_by(*plans.get(
            ordering, ["display_order", "-submitted_attempts", "id"]))


class PublicPracticeSetDetailView(generics.RetrieveAPIView):
    """
    GET /quizzes/public/sets/<slug>/ — the set and its paper.

    Looked up by SLUG, not id: these URLs are shared and bookmarked, and a
    UUID in the address bar tells a visitor nothing.

    Note: A DRAFT set 404s here rather than 403ing. "You may not see this" would
    confirm that a set by that name exists, which is information an anonymous
    visitor has no business getting from an unpublished editorial draft.
    """
    serializer_class = PracticeSetDetailSerializer
    permission_classes = [IsPublicQuizHubEnabled]
    lookup_field = "slug"

    def get_queryset(self):
        return (PracticeSet.objects
                .filter(status=PracticeSet.STATUS_PUBLISHED)
                .select_related("subject_tag", "exam_tag"))


class PublicRailListView(APIView):
    """
    GET /quizzes/public/rails/ — the subject tiles and exam chips.

    Hidden tags never appear at all. `soon` ones DO appear, because the
    design renders them greyed out with a "Soon" label — hiding them would
    lose the "this is coming" signal the product decision asked for.

    Counts are annotated in ONE query rather than per tag, and with
    `distinct=True`: counting across the questions M2M without it multiplies
    a tag's count by its questions' other joins. That is the exact trap the
    workspace CLAUDE.md calls out (2 subjects reported as 6).
    """
    permission_classes = [IsPublicQuizHubEnabled]

    def get(self, request):
        publishable = Question.objects.publishable().filter(quiz__isnull=True)
        publishable_ids = publishable.values("id")
        tags = (QuestionTag.objects
                .filter(kind__in=[QuestionTag.KIND_SUBJECT, QuestionTag.KIND_EXAM])
                .exclude(status=QuestionTag.STATUS_HIDDEN)
                .select_related("cover_image")
                .annotate(
                    publishable_count=Count(
                        "questions",
                        filter=Q(questions__in=publishable_ids),
                        distinct=True,
                    ),
                    # distinct=True on BOTH, or the two joins multiply each
                    # other and every count inflates — 2 sets reported as 6.
                    published_set_count=Count(
                        "practice_sets",
                        filter=Q(practice_sets__status=(
                            PracticeSet.STATUS_PUBLISHED)),
                        distinct=True,
                    ),
                )
                .order_by("kind", "display_order", "label"))
        data = PublicRailSerializer(
            tags, many=True, context={"request": request}).data
        subjects = [t for t in data if t["kind"] == QuestionTag.KIND_SUBJECT]
        return Response({
            "subjects": subjects,
            "exams": [t for t in data if t["kind"] == QuestionTag.KIND_EXAM],
            # The hero's counts. They ship here rather than as hardcoded copy
            # because "1,000+ questions" over a bank holding 40 is the exact
            # kind of claim this page cannot afford to get wrong.
            #
            # `questions` is a DISTINCT count of the questions themselves, not
            # the sum of the per-tag counts above — a question carrying both a
            # subject and an exam tag would otherwise be counted twice.
            "stats": {
                "questions": publishable.distinct().count(),
                # Subjects a visitor can actually open, i.e. after the degrade
                # rule. Counting rows with status='live' would include one an
                # admin flagged live over an empty bank.
                "subjects": sum(
                    1 for t in subjects
                    if t["status"] == QuestionTag.STATUS_LIVE),
                "sets": PracticeSet.objects.filter(
                    status=PracticeSet.STATUS_PUBLISHED).count(),
            },
        })


class PublicAttemptStartView(APIView):
    """
    POST /quizzes/public/sets/<slug>/attempts/ → {attempt_id, questions[]}

    Note: The snapshot happens here, and it is the whole reason starting an
    attempt is a POST rather than the client just grading itself against the
    detail endpoint. A PracticeSet resolves its questions with a live query
    (Phase 5), so its membership drifts as curation lands. Writing one
    PublicAttemptAnswer row per served question freezes the paper, and the
    submit and review endpoints read ONLY those rows. Without this a learner
    could be shown a review of ten questions they were never asked.

    Anonymous callers get a row with account=NULL. The returned id is a
    capability — hold it to submit and to read the review back.

    Note: THROTTLED. This is the app's only anonymous endpoint that writes on
    every call, so it is the one that can be flooded into filling a table.
    See the `quiz_attempt_start` rate for why the cap is generous rather
    than tight.
    """
    permission_classes = [IsPublicQuizHubEnabled]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "quiz_attempt_start"

    @transaction.atomic
    def post(self, request, slug):
        practice_set = get_object_or_404(
            PracticeSet.objects.select_related("subject_tag"),
            slug=slug, status=PracticeSet.STATUS_PUBLISHED)
        # A fresh random draw per attempt (see draw_questions). The snapshot
        # below is what makes that safe.
        questions = practice_set.draw_questions()
        if not questions:
            # A published set over a subject nobody has curated yet. Better a
            # readable refusal than an attempt with a zero-question paper.
            return Response(
                {"detail": "This set has no questions ready yet."},
                status=status.HTTP_409_CONFLICT)

        attempt = PublicAttempt.objects.create(
            practice_set=practice_set,
            account=request.user if request.user.is_authenticated else None,
            total=len(questions),
        )
        PublicAttemptAnswer.objects.bulk_create([
            PublicAttemptAnswer(attempt=attempt, question=q, order=i)
            for i, q in enumerate(questions)
        ])
        return Response(
            {
                "attempt_id": str(attempt.id),
                "total": attempt.total,
                # The player used to title and time itself from the card in
                # the loaded list, so a set opened by link (or not on page 1)
                # got "Practice set" and a 10-minute clock.
                "title": practice_set.title,
                "minutes": practice_set.minutes,
                "subject": practice_set.subject_tag.label,
                "subject_slug": practice_set.subject_tag.slug,
                "questions": QuestionPublicSerializer(questions, many=True).data,
            },
            status=status.HTTP_201_CREATED,
        )


def _attempt_for(request, pk):
    """Fetch an attempt, enforcing ownership.

    The id is a capability, which is enough for an anonymous attempt — only
    the browser that started it has the UUID. But once an attempt belongs to
    an ACCOUNT, a leaked id must not expose that person's history, so a
    signed-in attempt is readable only by its owner. 404 rather than 403:
    confirming the row exists is itself a small leak.
    """
    attempt = get_object_or_404(
        PublicAttempt.objects.select_related("practice_set"), pk=pk)
    if attempt.account_id and attempt.account_id != getattr(
            request.user, "id", None):
        raise Http404
    return attempt


class PublicAttemptSubmitView(APIView):
    """
    POST /quizzes/public/attempts/<uuid>/submit/  {answers:[{question, choice}]}

    Grades against the SNAPSHOT, never against the set. A question the client
    omits stays blank rather than erroring, so a half-finished paper still
    produces a reviewable attempt.

    `is_correct` and `score` are frozen here. An admin who fixes an answer key
    next week must not retroactively change a score somebody already saw.
    """
    permission_classes = [IsPublicQuizHubEnabled]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "quiz_attempt_submit"

    @transaction.atomic
    def post(self, request, pk):
        attempt = _attempt_for(request, pk)
        if attempt.is_submitted:
            # Idempotent-ish: re-submitting would let someone improve a score
            # after reading the review they already received.
            return Response(
                {"detail": "This attempt has already been submitted."},
                status=status.HTTP_409_CONFLICT)

        serializer = PublicAttemptSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        chosen = {row["question"]: row["choice"]
                  for row in serializer.validated_data["answers"]}

        rows = list(attempt.answers.select_related("question")
                    .prefetch_related("question__choices"))
        score = 0
        for row in rows:
            choice_id = chosen.get(str(row.question_id))
            picked = None
            if choice_id:
                # Scoped to THIS question's choices: without that, a client
                # could send another question's correct choice id and be
                # graded against it.
                picked = next((c for c in row.question.choices.all()
                               if str(c.id) == str(choice_id)), None)
            row.selected_choice = picked
            row.selected_text = picked.text[:500] if picked else ""
            row.is_correct = bool(picked and picked.is_correct)
            if row.is_correct:
                score += 1
        PublicAttemptAnswer.objects.bulk_update(
            rows, ["selected_choice", "selected_text", "is_correct"])

        attempt.score = score
        attempt.submitted_at = timezone.now()
        attempt.save(update_fields=["score", "submitted_at"])
        # Prefetched like PublicAttemptDetailView: refresh_from_db() left the
        # review serializing ~3 queries per question.
        attempt = PublicAttempt.objects.select_related("practice_set").prefetch_related(
            "answers__question__choices").get(pk=attempt.pk)
        return Response(PublicAttemptReviewSerializer(attempt).data)


class PublicAttemptDetailView(APIView):
    """
    GET /quizzes/public/attempts/<uuid>/ — the review.

    Note: Refuses BEFORE submission. This response carries the correct choice and
    the explanation for every question; serving it mid-attempt would hand over
    the answer key to anyone who opened a second tab.
    """
    permission_classes = [IsPublicQuizHubEnabled]

    def get(self, request, pk):
        attempt = _attempt_for(request, pk)
        if not attempt.is_submitted:
            return Response(
                {"detail": "Submit this attempt before reading its review."},
                status=status.HTTP_409_CONFLICT)
        attempt = PublicAttempt.objects.select_related("practice_set").prefetch_related(
            "answers__question__choices").get(pk=attempt.pk)
        return Response(PublicAttemptReviewSerializer(attempt).data)


class PublicPersonalSummaryView(APIView):
    """
    GET /quizzes/public/me/summary/ — the hub's four signed-in panels.

    Performance insights, recently attempted, recommendations and the streak,
    all derived from this account's own submitted attempts. See
    `quizzes/public_insights.py` for why several figures the design's fixture
    carried ("+6% this month", "Top 12% of learners") are absent rather than
    approximated.

    Guests get 401 and the page renders no panels at all — the product
    decision is *hidden, never faked*, so there is no anonymous variant of
    this response and no empty-state shaped like data.
    """
    permission_classes = [IsAuthenticated, IsPublicQuizHubEnabled]

    def get(self, request):
        return Response(build_summary(request.user))


class AdminPracticeSetListCreateView(generics.ListCreateAPIView):
    """
    GET/POST /quizzes/admin/sets/

    Until this existed a practice set could only be made from a Django shell,
    which meant the public hub had an API and no way to put anything on it.
    """
    serializer_class = AdminPracticeSetSerializer
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]
    pagination_class = BankQuestionPagination

    def get_queryset(self):
        qs = PracticeSet.objects.select_related("subject_tag", "exam_tag")
        subject = self.request.query_params.get("subject", "").strip()
        state = self.request.query_params.get("status", "").strip()
        search = self.request.query_params.get("search", "").strip()
        if subject:
            qs = qs.filter(subject_tag_id=subject)
        if state:
            qs = qs.filter(status=state)
        if search:
            qs = qs.filter(Q(title__icontains=search)
                           | Q(description__icontains=search))
        return qs


class AdminPracticeSetDetailView(APIView):
    """
    GET/PATCH/DELETE /quizzes/admin/sets/<uuid:pk>/

    DELETE refuses with 409 once anyone has attempted it —
    `PublicAttempt.practice_set` is PROTECT, and a learner's result must not
    disappear because an editor tidied up. Unpublish it instead.
    """
    permission_classes = [IsAuthenticated, IsAdmin, IsPublicQuizHubEnabled]

    def get_object(self, pk):
        return get_object_or_404(
            PracticeSet.objects.select_related("subject_tag", "exam_tag"), pk=pk)

    def get(self, request, pk):
        return Response(AdminPracticeSetSerializer(self.get_object(pk)).data)

    def patch(self, request, pk):
        practice_set = self.get_object(pk)
        serializer = AdminPracticeSetSerializer(
            practice_set, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            AdminPracticeSetSerializer(self.get_object(pk)).data)

    def delete(self, request, pk):
        practice_set = self.get_object(pk)
        attempts = practice_set.attempts.count()
        if attempts:
            return Response(
                {
                    "detail": (
                        "People have already practised this set, and deleting "
                        "it would take their results with it. Set it back to "
                        "draft to remove it from the site."
                    ),
                    "attempt_count": attempts,
                },
                status=status.HTTP_409_CONFLICT,
            )
        practice_set.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
