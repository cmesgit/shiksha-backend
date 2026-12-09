"""Regression tests for the 2026-12-09 quiz reconcile pass.

Each class pins one defect found by auditing the four quiz clients (public
site, admin, teacher, student) against this backend. Read the docstring of
the code each test names for the full reasoning; these only pin behaviour.
"""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from courses.models import TeachingAssignment
from global_settings.models import GlobalSettings
from quizzes.models import (
    Choice, PracticeSet, Question, QuestionTag, Quiz, QuizAttempt,
    StudentAnswer,
)
from quizzes.tests import QuizHubAdminAPITestBase, _Phase4Base


class SubmitScoringIntegrityTest(_Phase4Base):
    """QuizSubmitSerializer.save — one answer per question, stored answers win."""

    def test_repeating_every_option_does_not_score_full_marks(self):
        quiz = self._quiz(questions=3)
        payload = []
        for q in self.qs:
            payload += [(q, q.wrong), (q, q.right)]
        attempt = self._submit(quiz, payload)
        # First item per question is the answer: all wrong.
        self.assertEqual(attempt.score, 0)
        self.assertEqual(attempt.answers.count(), 3)

    def test_repeating_a_correct_answer_cannot_exceed_total(self):
        quiz = self._quiz(questions=2)
        attempt = self._submit(quiz, [(self.qs[0], self.qs[0].right)] * 5)
        self.assertEqual(attempt.score, 1)

    def test_practice_submit_keeps_answers_recorded_by_check(self):
        quiz = self._quiz(quiz_type=Quiz.TYPE_PRACTICE, questions=2)
        c = self._student()
        self.assertEqual(c.post(f"/api/quizzes/{quiz.id}/start/", {}, format="json").status_code, 200)
        q0 = self.qs[0]
        r = c.post(f"/api/quizzes/{quiz.id}/questions/{q0.id}/check/",
                   {"selected_choice": str(q0.wrong.id)}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        # Having read the correct answer off the feedback, resubmit it.
        r = c.post(f"/api/student/quizzes/{quiz.id}/submit/", {"answers": [
            {"question": str(q0.id), "selected_choice": str(q0.right.id)},
            {"question": str(self.qs[1].id), "selected_choice": str(self.qs[1].right.id)},
        ]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        attempt = QuizAttempt.objects.get(quiz=quiz, learner_profile=self.profile)
        self.assertEqual(attempt.score, 1)  # q0 stays wrong, q1 right
        self.assertFalse(attempt.answers.get(question=q0).is_correct)

    def test_resume_returns_recorded_practice_answers_and_server_time(self):
        quiz = self._quiz(quiz_type=Quiz.TYPE_PRACTICE, questions=2)
        c = self._student()
        first = c.post(f"/api/quizzes/{quiz.id}/start/", {}, format="json")
        self.assertIn("server_now", first.data)
        q0 = self.qs[0]
        c.post(f"/api/quizzes/{quiz.id}/questions/{q0.id}/check/",
               {"selected_choice": str(q0.right.id)}, format="json")
        again = c.post(f"/api/quizzes/{quiz.id}/start/", {}, format="json")
        self.assertEqual(again.data["attempt_id"], first.data["attempt_id"])
        self.assertEqual(len(again.data["answered"]), 1)
        self.assertEqual(again.data["answered"][0]["question"], q0.id)
        self.assertTrue(again.data["answered"][0]["is_correct"])

    def test_mock_resume_never_returns_answers(self):
        quiz = self._quiz(questions=2)
        c = self._student()
        c.post(f"/api/quizzes/{quiz.id}/start/", {}, format="json")
        again = c.post(f"/api/quizzes/{quiz.id}/start/", {}, format="json")
        self.assertEqual(again.data["answered"], [])


class ExpiredAttemptQuotaTest(_Phase4Base):
    """StartQuizView — a lapsed attempt on a rationed quiz burns the attempt."""

    def _lapse(self, quiz):
        c = self._student()
        c.post(f"/api/quizzes/{quiz.id}/start/", {}, format="json")
        QuizAttempt.objects.filter(quiz=quiz).update(
            started_at=timezone.now() - timedelta(hours=2))
        return c

    def test_lapsed_attempt_counts_toward_max_attempts(self):
        quiz = self._quiz(max_attempts=1)
        quiz.time_limit_minutes = 10
        quiz.save()
        c = self._lapse(quiz)
        r = c.post(f"/api/quizzes/{quiz.id}/start/", {"new_attempt": True}, format="json")
        self.assertTrue(r.data.get("attempts_exhausted"), r.data)

    def test_lapsed_attempt_without_quota_is_still_discarded(self):
        quiz = self._quiz()
        quiz.time_limit_minutes = 10
        quiz.save()
        c = self._lapse(quiz)
        r = c.post(f"/api/quizzes/{quiz.id}/start/", {}, format="json")
        self.assertEqual(r.data["detail"], "Quiz started successfully.")
        self.assertEqual(QuizAttempt.objects.filter(quiz=quiz).count(), 1)


class BuilderStructureLockTest(_Phase4Base):
    """BulkAddQuestionsView.put — answers on record freeze the structure."""

    def _payload(self, quiz, **override):
        rows = []
        for q in quiz.questions.order_by("order"):
            rows.append({
                "id": str(q.id), "text": q.text, "marks": q.marks,
                "explanation": q.explanation, "order": q.order,
                "choices": [{"id": str(c.id), "text": c.text, "is_correct": c.is_correct}
                            for c in q.choices.all()],
            })
        return rows

    def _put(self, quiz, rows):
        return self._teacher().put(f"/api/teacher/quizzes/{quiz.id}/questions/bulk/",
                                   {"questions": rows}, format="json")

    def setUp(self):
        self.quiz = self._quiz(questions=2)
        self.attempt = self._submit(self.quiz, [(self.qs[0], self.qs[0].right)])

    def test_wording_fix_keeps_every_answer(self):
        rows = self._payload(self.quiz)
        rows[0]["text"] = "Q0 (typo fixed)"
        rows[0]["choices"][0]["text"] += " (clearer)"
        r = self._put(self.quiz, rows)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(StudentAnswer.objects.filter(attempt=self.attempt).count(), 1)
        self.assertEqual(Question.objects.get(id=self.qs[0].id).text, "Q0 (typo fixed)")

    def test_removing_a_question_is_refused(self):
        r = self._put(self.quiz, self._payload(self.quiz)[:1])
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(StudentAnswer.objects.filter(attempt=self.attempt).count(), 1)

    def test_moving_the_correct_answer_is_refused(self):
        rows = self._payload(self.quiz)
        for c in rows[0]["choices"]:
            c["is_correct"] = not c["is_correct"]
        self.assertEqual(self._put(self.quiz, rows).status_code, 409)

    def test_changing_marks_is_refused(self):
        rows = self._payload(self.quiz)
        rows[1]["marks"] = 5
        self.assertEqual(self._put(self.quiz, rows).status_code, 409)

    def test_unanswered_quiz_is_still_freely_editable(self):
        fresh = self._quiz(questions=2)
        r = self._put(fresh, self._payload(fresh)[:1])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(fresh.questions.count(), 1)


class DeleteQuizGuardTest(_Phase4Base):
    def test_unassigned_quiz_with_attempts_needs_force(self):
        quiz = self._quiz(questions=1)
        self._submit(quiz, [(self.qs[0], self.qs[0].right)])
        Quiz.objects.filter(id=quiz.id).update(is_assigned=False)
        r = self._teacher().delete(f"/api/teacher/quizzes/{quiz.id}/delete/")
        self.assertEqual(r.status_code, 409, r.content)
        self.assertTrue(Quiz.objects.filter(id=quiz.id).exists())


class RemindAudienceTest(_Phase4Base):
    """TeacherQuizRemindView — batch-scoped, assigned-only, rate-limited."""

    def setUp(self):
        cache.clear()

    def _remind(self, quiz):
        return self._teacher().post(f"/api/teacher/quizzes/{quiz.id}/remind/")

    def test_other_batch_is_not_reminded(self):
        from courses.models import Batch
        quiz = self._quiz(questions=1)
        other = Batch.objects.create(course=self.course, name="10-B", code="P4B")
        quiz.batches.set([other])
        with mock.patch("notifications.services.notify") as notify:
            r = self._remind(quiz)
        self.assertEqual(r.data["count"], 0, r.data)
        notify.assert_not_called()

    def test_unassigned_quiz_is_refused(self):
        quiz = self._quiz(questions=1)
        Quiz.objects.filter(id=quiz.id).update(is_assigned=False)
        self.assertEqual(self._remind(quiz).status_code, 400)

    def test_second_reminder_within_the_hour_is_refused(self):
        quiz = self._quiz(questions=1)
        with mock.patch("notifications.services.notify"):
            self.assertEqual(self._remind(quiz).status_code, 200)
            self.assertEqual(self._remind(quiz).status_code, 429)


class AssignBatchAuthorityTest(_Phase4Base):
    """QuizAssignSerializer.validate_batch_ids — only batches you teach."""

    def _assign(self, quiz, batch_ids):
        return self._teacher().patch(f"/api/teacher/quizzes/{quiz.id}/assign/",
                                     {"assign": True, "batch_ids": batch_ids}, format="json")

    def test_batch_only_teacher_cannot_go_course_wide(self):
        quiz = self._quiz(questions=1)
        self.assertEqual(self._assign(quiz, []).status_code, 400)

    def test_batch_only_teacher_cannot_assign_a_batch_they_dont_teach(self):
        from courses.models import Batch
        quiz = self._quiz(questions=1)
        other = Batch.objects.create(course=self.course, name="10-B", code="P4C")
        self.assertEqual(self._assign(quiz, [str(other.id)]).status_code, 400)

    def test_own_batch_is_allowed(self):
        quiz = self._quiz(questions=1)
        r = self._assign(quiz, [str(self.batch.id)])
        self.assertEqual(r.status_code, 200, r.content)

    def test_course_wide_teacher_may_go_course_wide(self):
        TeachingAssignment.objects.create(
            batch=None, subject=self.subject, teacher=self.teacher, is_active=True)
        quiz = self._quiz(questions=1)
        self.assertEqual(self._assign(quiz, []).status_code, 200)


class AIDraftingGateTest(_Phase4Base):
    def test_flag_off_refuses(self):
        gs = GlobalSettings.load()
        gs.ai_question_drafting_enabled = False
        gs.save()
        r = self._teacher().post("/api/teacher/quizzes/generate-ai/",
                                 {"topic": "Optics"}, format="json")
        self.assertEqual(r.status_code, 403, r.content)


class TagPracticeSetGuardTest(QuizHubAdminAPITestBase):
    def setUp(self):
        super().setUp()
        self.subject = QuestionTag.objects.create(
            kind=QuestionTag.KIND_SUBJECT, label="History")
        self.subject2 = QuestionTag.objects.create(
            kind=QuestionTag.KIND_SUBJECT, label="Hist.")
        self.exam = QuestionTag.objects.create(kind=QuestionTag.KIND_EXAM, label="SSC")
        self.exam2 = QuestionTag.objects.create(kind=QuestionTag.KIND_EXAM, label="SSC CGL")
        self.pset = PracticeSet.objects.create(
            title="History 01", subject_tag=self.subject2, exam_tag=self.exam2,
            question_count=5)

    def test_delete_refuses_a_tag_used_by_a_set(self):
        for tag in (self.subject2, self.exam2):
            r = self._admin().delete(f"/api/quizzes/admin/tags/{tag.id}/")
            self.assertEqual(r.status_code, 409, r.content)
        self.pset.refresh_from_db()
        self.assertEqual(self.pset.exam_tag_id, self.exam2.id)

    def test_merge_repoints_practice_sets(self):
        url = "/api/quizzes/admin/tags/merge/"
        r = self._admin().post(url, {"source_ids": [str(self.subject2.id)],
                                     "target_id": str(self.subject.id)}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self._admin().post(url, {"source_ids": [str(self.exam2.id)],
                                     "target_id": str(self.exam.id)}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.pset.refresh_from_db()
        self.assertEqual(self.pset.subject_tag_id, self.subject.id)
        self.assertEqual(self.pset.exam_tag_id, self.exam.id)

    def test_merge_with_malformed_id_is_a_400(self):
        r = self._admin().post("/api/quizzes/admin/tags/merge/",
                               {"source_ids": ["nope"], "target_id": str(self.subject.id)},
                               format="json")
        self.assertEqual(r.status_code, 400)


class BankQuestionChoiceIdentityTest(QuizHubAdminAPITestBase):
    def test_explanation_only_edit_keeps_choice_ids(self):
        r = self._admin().post("/api/quizzes/admin/bank/", self._mcq(), format="json")
        self.assertEqual(r.status_code, 201, r.content)
        qid = r.data["id"]
        before = set(Choice.objects.filter(question_id=qid).values_list("id", flat=True))
        body = self._mcq(explanation="Delhi is the capital.")
        r = self._admin().patch(f"/api/quizzes/admin/bank/{qid}/", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        after = set(Choice.objects.filter(question_id=qid).values_list("id", flat=True))
        self.assertEqual(before, after)

    def test_reworded_choice_keeps_its_id(self):
        r = self._admin().post("/api/quizzes/admin/bank/", self._mcq(), format="json")
        qid = r.data["id"]
        before = set(Choice.objects.filter(question_id=qid).values_list("id", flat=True))
        body = self._mcq()
        body["choices"][1]["text"] = "Bombay"
        r = self._admin().patch(f"/api/quizzes/admin/bank/{qid}/", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        after = Choice.objects.filter(question_id=qid)
        self.assertEqual(before, set(after.values_list("id", flat=True)))
        self.assertTrue(after.filter(text="Bombay", is_correct=False).exists())


# ── Follow-up pass (2026-12-09, second round) ───────────────────────────────

class RejectHidesQuizTest(_Phase4Base):
    """AdminQuizReviewView — rejecting takes the quiz down (product decision)."""

    def test_reject_unassigns_and_keeps_attempts(self):
        from accounts.models import User
        quiz = self._quiz(questions=1)
        self._submit(quiz, [(self.qs[0], self.qs[0].right)])
        Quiz.objects.filter(id=quiz.id).update(review_status=Quiz.REVIEW_PENDING)
        admin = User.objects.create_user(
            username="rj_admin", email="rj_admin@test.com", password="x",
            is_verified=True, is_staff=True, is_superuser=True)
        c = APIClient()
        c.force_authenticate(user=admin, token={"context": "admin"})
        r = c.post(f"/api/quizzes/admin/{quiz.id}/review/",
                   {"action": "reject", "reason": "Answer key is wrong"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        quiz.refresh_from_db()
        self.assertFalse(quiz.is_assigned)
        self.assertEqual(quiz.review_status, Quiz.REVIEW_REJECTED)
        self.assertEqual(quiz.attempts.count(), 1)
        self.assertTrue(quiz.is_editable)


class OneAnswerPerQuestionConstraintTest(_Phase4Base):
    def test_database_refuses_a_second_answer(self):
        from django.db import IntegrityError, transaction
        quiz = self._quiz(questions=1)
        attempt = self._submit(quiz, [(self.qs[0], self.qs[0].right)])
        with self.assertRaises(IntegrityError), transaction.atomic():
            StudentAnswer.objects.create(
                attempt=attempt, question=self.qs[0],
                selected_choice=self.qs[0].wrong, is_correct=False)


class ClassAverageOnePerLearnerTest(_Phase4Base):
    def test_own_retakes_do_not_pool_into_the_class_average(self):
        quiz = self._quiz(questions=2)
        self._submit(quiz, [])                                   # 0 / 2
        second = self._submit(quiz, [(q, q.right) for q in self.qs], new_attempt=True)
        r = self._student().get(f"/api/quizzes/{quiz.id}/result/",
                                {"attempt": str(second.id)})
        self.assertEqual(r.status_code, 200, r.content)
        # Only this learner, counted once, at the viewed attempt: 100%, not 50%.
        self.assertEqual(r.data["class_avg_percent"], 100.0)


class StaffingRequiredToMutateTest(_Phase4Base):
    """Owning a quiz is not enough once the teaching assignment has ended."""

    def setUp(self):
        self.quiz = self._quiz(questions=1)
        TeachingAssignment.objects.filter(teacher=self.teacher).update(is_active=False)

    def test_unstaffed_owner_cannot_assign_or_delete(self):
        c = self._teacher()
        r = c.patch(f"/api/teacher/quizzes/{self.quiz.id}/assign/",
                    {"assign": False}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        r = c.delete(f"/api/teacher/quizzes/{self.quiz.id}/delete/?force=true")
        self.assertEqual(r.status_code, 403, r.content)
        self.assertTrue(Quiz.objects.filter(id=self.quiz.id).exists())

    def test_co_teacher_can_read_the_answer_key(self):
        TeachingAssignment.objects.create(
            batch=self.batch, subject=self.subject, teacher=self.other_teacher,
            is_active=True)
        r = self._teacher(self.other_teacher).get(f"/api/quizzes/{self.quiz.id}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("is_correct", r.data["questions"][0]["choices"][0])


class ThrottleIdentityTest(TestCase):
    """NUM_PROXIES=1: the throttle keys on the address nginx appended, so a
    forged X-Forwarded-For no longer buys a fresh bucket."""

    def test_forged_forwarded_for_is_ignored(self):
        from django.test import RequestFactory
        from rest_framework.request import Request
        from rest_framework.throttling import SimpleRateThrottle

        class _T(SimpleRateThrottle):
            rate = "1/min"

        rf = RequestFactory()
        t = _T()
        a = Request(rf.get("/", HTTP_X_FORWARDED_FOR="1.1.1.1, 203.0.113.9"))
        b = Request(rf.get("/", HTTP_X_FORWARDED_FOR="9.9.9.9, 203.0.113.9"))
        self.assertEqual(t.get_ident(a), "203.0.113.9")
        self.assertEqual(t.get_ident(a), t.get_ident(b))


class ResultReportsPenaltyTest(_Phase4Base):
    def test_mock_result_carries_rate_and_deduction(self):
        quiz = self._quiz(questions=2)
        Quiz.objects.filter(id=quiz.id).update(
            quiz_type=Quiz.TYPE_MOCK, negative_marks_per_wrong=0.25,
            time_limit_minutes=30)
        att = self._submit(quiz, [(self.qs[0], self.qs[0].right),
                                  (self.qs[1], self.qs[1].wrong)])
        r = self._student().get(f"/api/quizzes/{quiz.id}/result/",
                                {"attempt": str(att.id)})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("negative_marks_per_wrong", r.data, sorted(r.data))
        self.assertEqual(r.data["negative_marks_per_wrong"], 0.25)
        self.assertEqual(r.data["wrong_count"], 1)
        self.assertEqual(r.data["penalty_deducted"], 0.25)


class DraftViewReportsOwnershipTest(_Phase4Base):
    def test_is_owner_true_for_creator_false_for_co_teacher(self):
        quiz = self._quiz(questions=1)
        r = self._teacher().get(f"/api/quizzes/{quiz.id}/draft/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.data["is_owner"])
        # One active primary per (batch, subject): hand the subject over.
        TeachingAssignment.objects.filter(teacher=self.teacher).update(is_active=False)
        TeachingAssignment.objects.create(
            batch=self.batch, subject=self.subject, teacher=self.other_teacher,
            is_active=True)
        r = self._teacher(self.other_teacher).get(f"/api/quizzes/{quiz.id}/draft/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.data["is_owner"])
