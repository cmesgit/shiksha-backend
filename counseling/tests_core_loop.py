"""The student <-> counsellor booking loop, leg by leg.

Written alongside the 2026-12-08 "core loop" fixes (COUNSELLING_FLOW_PLAN.md
P1). Every leg was driven on dev first and each assertion here pins a
behaviour that was wrong there:

  * approve/decline notified nobody (notify(user=...) TypeError, swallowed);
  * a PENDING request did not hold its slot — a second family booked it;
  * a pending request could not be withdrawn;
  * a pending booking was announced "Appointment confirmed";
  * an unknown action string declined a booking;
  * a session could be completed before it started, and a link/report
    attached to a declined one;
  * reschedule checked only an identical start time, not availability or
    overlap, and told nobody;
  * siblings on one account listed each other's sessions and reports;
  * suspending a counsellor left their future sessions "confirmed";
  * nothing ever ended an unanswered request.

The notification assertions read Notification rows, because the old bug
lived exactly in the gap between "the view returned 200" and "the student
was told".
"""

import re
from datetime import time, timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import LearnerProfile
from counseling import services
from counseling.models import (
    Appointment, AvailabilitySlot, CounselorProfile, SessionReport,
)
from counseling.tasks import expire_stale_requests
from notifications import policy as P
from notifications.models import Notification

User = get_user_model()

CREATE = "/api/counseling/appointments/create/"
LIST = "/api/counseling/appointments/"
REPORTS = "/api/counseling/reports/"


def cancel(a): return f"/api/counseling/appointments/{a}/cancel/"
def resched(a): return f"/api/counseling/appointments/{a}/reschedule/"
def act(a, action): return f"/api/counseling/counselor/appointments/{a}/{action}/request/"
def complete(a): return f"/api/counseling/counselor/appointments/{a}/complete/"
def link(a): return f"/api/counseling/counselor/appointments/{a}/meeting-link/"
def report(a): return f"/api/counseling/counselor/appointments/{a}/report/"
def slots(c): return f"/api/counseling/counselors/{c}/slots/?days=10"


def local_at(days, hour, minute=0):
    return timezone.localtime(timezone.now() + timedelta(days=days)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


class LoopBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.student = User.objects.create_user(
            email="cl-student@example.com", username="clstudent", password="x" * 14)
        cls.learner = LearnerProfile.objects.create(
            account=cls.student, display_name="Rohan Lal", is_default=True)

        # A parent account with two children — the sibling-privacy case.
        cls.parent = User.objects.create_user(
            email="cl-parent@example.com", username="clparent", password="x" * 14)
        cls.parent_self = LearnerProfile.objects.create(
            account=cls.parent, display_name="Meera", is_default=True,
            relationship=LearnerProfile.RELATIONSHIP_SELF)
        cls.child_a = LearnerProfile.objects.create(
            account=cls.parent, display_name="Child A",
            relationship=LearnerProfile.RELATIONSHIP_DEPENDENT)
        cls.child_b = LearnerProfile.objects.create(
            account=cls.parent, display_name="Child B",
            relationship=LearnerProfile.RELATIONSHIP_DEPENDENT)

        cls.cuser = User.objects.create_user(
            email="cl-counsellor@example.com", username="clcounsellor", password="x" * 14)
        cls.counselor = CounselorProfile.objects.create(
            user=cls.cuser, display_name="Asha Verma",
            status=CounselorProfile.STATUS_APPROVED, is_listed=True,
            session_duration_minutes=45)
        for wd in range(7):
            AvailabilitySlot.objects.create(
                counselor=cls.counselor, weekday=wd,
                start_time=time(9, 0), end_time=time(18, 0))

    def set_approval(self, on):
        from global_settings.models import GlobalSettings
        gs = GlobalSettings.objects.first() or GlobalSettings.objects.create()
        gs.counselling_booking_requires_approval = on
        gs.save()

    def as_user(self, user, profile=None):
        token = {"context": "learner", "active_profile": str(profile.id)} if profile else None
        self.client.force_authenticate(user, token=token)

    def appt(self, status=Appointment.STATUS_CONFIRMED, when=None,
             learner=None, booked_by=None):
        return Appointment.objects.create(
            learner_profile=learner or self.learner,
            booked_by=booked_by or self.student,
            counselor=self.counselor,
            scheduled_at=when or local_at(3, 11),
            duration_minutes=45, status=status)

    def notes(self, user, verb=None):
        qs = Notification.objects.filter(recipient=user)
        if verb:
            qs = qs.filter(verb=verb)
        return list(qs.order_by("id"))


# ── Booking ────────────────────────────────────────────────────────────

class BookingTests(LoopBase):
    def test_instant_booking_is_confirmed_and_says_so(self):
        self.set_approval(False)
        self.as_user(self.student)
        res = self.client.post(CREATE, {"counselor_id": self.counselor.id,
                                        "scheduled_at": local_at(3, 11).isoformat()},
                               format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["status"], "confirmed")
        [n] = self.notes(self.student, "counseling.booked")
        self.assertEqual(n.title, "Appointment confirmed")

    def test_a_request_is_announced_as_a_request_not_a_confirmation(self):
        self.set_approval(True)
        self.as_user(self.student)
        res = self.client.post(CREATE, {"counselor_id": self.counselor.id,
                                        "scheduled_at": local_at(3, 11).isoformat()},
                               format="json")
        self.assertEqual(res.data["status"], "pending")
        self.assertEqual(self.notes(self.student, "counseling.booked"), [])
        [n] = self.notes(self.student, "counseling.requested")
        self.assertEqual(n.title, "Session requested")
        [c] = self.notes(self.cuser, "counseling.requested")
        self.assertIn("New request", c.title)

    def test_a_pending_request_holds_its_slot(self):
        self.set_approval(True)
        when = local_at(3, 11)
        self.appt(status=Appointment.STATUS_PENDING, when=when)
        self.assertNotIn(when, services.bookable_slots(self.counselor, days=10))
        self.as_user(self.parent)
        res = self.client.post(CREATE, {"counselor_id": self.counselor.id,
                                        "scheduled_at": when.isoformat(),
                                        "learner_profile_id": str(self.child_a.id)},
                               format="json")
        self.assertEqual(res.status_code, 409)

    def test_requests_need_two_hours_notice(self):
        self.set_approval(True)
        soon = timezone.now() + timedelta(minutes=50)
        self.as_user(self.student)
        res = self.client.post(CREATE, {"counselor_id": self.counselor.id,
                                        "scheduled_at": soon.isoformat()}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Appointment.objects.exists())

    def test_slots_hide_times_a_request_could_only_expire_in(self):
        self.set_approval(True)
        res = self.client.get(slots(self.counselor.id))
        cutoff = timezone.now() + services.REQUEST_MIN_LEAD
        from django.utils.dateparse import parse_datetime
        self.assertTrue(all(parse_datetime(s) > cutoff for s in res.data["slots"]))


# ── Approve / decline ──────────────────────────────────────────────────

class RequestActionTests(LoopBase):
    def setUp(self):
        self.as_user(self.cuser)

    def test_approving_tells_the_student(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        res = self.client.post(act(a.id, "approve"), {}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        a.refresh_from_db()
        self.assertEqual(a.status, "confirmed")
        [n] = self.notes(self.student, "counseling.booking_approved")
        self.assertIn("Asha Verma", n.title)

    def test_declining_tells_the_student_why(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        res = self.client.post(act(a.id, "decline"), {"reason": "On leave that week"},
                               format="json")
        self.assertEqual(res.status_code, 200, res.data)
        a.refresh_from_db()
        self.assertEqual((a.status, a.cancel_reason, a.cancelled_by_id),
                         ("rejected", "On leave that week", self.cuser.id))
        [n] = self.notes(self.student, "counseling.booking_declined")
        self.assertIn("On leave that week", n.body)

    def test_an_unknown_action_changes_nothing(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        res = self.client.post(act(a.id, "foo"), {"reason": "x"}, format="json")
        self.assertEqual(res.status_code, 404)
        a.refresh_from_db()
        self.assertEqual(a.status, "pending")


# ── Cancel / withdraw ──────────────────────────────────────────────────

class CancelTests(LoopBase):
    def test_student_can_withdraw_a_pending_request(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        self.as_user(self.student, self.learner)
        res = self.client.post(cancel(a.id), {"reason": "Found a time at school"},
                               format="json")
        self.assertEqual(res.status_code, 200, res.data)
        a.refresh_from_db()
        self.assertEqual(a.status, "cancelled")
        [n] = self.notes(self.cuser, "counseling.cancelled")
        self.assertTrue(n.title.startswith("Request withdrawn"))

    def test_a_counsellor_declines_rather_than_cancels_a_request(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        self.as_user(self.cuser)
        res = self.client.post(cancel(a.id), {"reason": "x"}, format="json")
        self.assertEqual(res.status_code, 400)
        a.refresh_from_db()
        self.assertEqual(a.status, "pending")

    def test_a_counsellor_can_still_cancel_a_confirmed_session(self):
        a = self.appt()
        self.as_user(self.cuser)
        res = self.client.post(cancel(a.id), {"reason": "Unwell"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(self.notes(self.student, "counseling.cancelled")), 1)

    def test_cannot_cancel_a_finished_session(self):
        a = self.appt(status=Appointment.STATUS_COMPLETED,
                      when=timezone.now() - timedelta(days=1))
        self.as_user(self.student)
        self.assertEqual(self.client.post(cancel(a.id), {}, format="json").status_code, 400)


# ── Running and closing the session ────────────────────────────────────

class SessionTests(LoopBase):
    def setUp(self):
        self.as_user(self.cuser)

    def test_cannot_complete_a_session_that_has_not_started(self):
        a = self.appt(when=timezone.now() + timedelta(hours=3))
        res = self.client.post(complete(a.id), {}, format="json")
        self.assertEqual(res.status_code, 400)
        a.refresh_from_db()
        self.assertEqual(a.status, "confirmed")

    def test_completing_asks_the_student_for_a_review(self):
        a = self.appt(when=timezone.now() - timedelta(minutes=50))
        res = self.client.post(complete(a.id), {}, format="json")
        self.assertEqual(res.data["status"], "completed")
        [n] = self.notes(self.student, "counseling.completed")
        self.assertEqual(n.payload.get("action"), "review")

    def test_no_show_is_recorded_and_the_student_told(self):
        a = self.appt(when=timezone.now() - timedelta(minutes=50))
        res = self.client.post(complete(a.id), {"no_show": True}, format="json")
        self.assertEqual(res.data["status"], "no_show")
        self.assertEqual(len(self.notes(self.student, "counseling.no_show")), 1)

    def test_no_meeting_link_on_a_declined_request(self):
        a = self.appt(status=Appointment.STATUS_REJECTED)
        res = self.client.post(link(a.id), {"meeting_link": "https://meet.example.com/x"},
                               format="json")
        self.assertEqual(res.status_code, 400)

    def test_no_report_on_a_request(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        res = self.client.put(report(a.id), {"summary": "x"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(SessionReport.objects.exists())

    def test_a_report_can_be_drafted_early_but_published_only_after(self):
        a = self.appt(when=timezone.now() + timedelta(days=1))
        self.assertEqual(self.client.put(report(a.id), {"summary": "Prep"},
                                         format="json").status_code, 200)
        self.assertEqual(self.client.put(report(a.id), {"publish": True},
                                         format="json").status_code, 400)
        Appointment.objects.filter(pk=a.pk).update(
            status=Appointment.STATUS_COMPLETED,
            scheduled_at=timezone.now() - timedelta(hours=1))
        res = self.client.put(report(a.id), {"publish": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["is_published"])


# ── Reschedule ─────────────────────────────────────────────────────────

class RescheduleRuleTests(LoopBase):
    def setUp(self):
        self.as_user(self.student, self.learner)

    def test_cannot_move_into_a_closed_hour(self):
        a = self.appt()
        res = self.client.patch(resched(a.id),
                                {"scheduled_at": local_at(4, 20).isoformat()}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_cannot_move_into_the_middle_of_another_session(self):
        """The old check only caught an IDENTICAL start time."""
        self.appt(when=local_at(4, 10), learner=self.child_a, booked_by=self.parent)
        a = self.appt()
        res = self.client.patch(resched(a.id),
                                {"scheduled_at": local_at(4, 10, 30).isoformat()},
                                format="json")
        self.assertEqual(res.status_code, 409)

    def test_moving_a_request_keeps_it_a_request_and_tells_the_counsellor(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        res = self.client.patch(resched(a.id),
                                {"scheduled_at": local_at(4, 14).isoformat()}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        a.refresh_from_db()
        self.assertEqual(a.status, "pending")
        [n] = self.notes(self.cuser, "counseling.rescheduled")
        self.assertTrue(n.title.startswith("Request moved"))

    def test_a_sibling_cannot_move_another_childs_session(self):
        a = self.appt(learner=self.child_a, booked_by=self.parent)
        self.as_user(self.parent, self.child_b)
        res = self.client.patch(resched(a.id),
                                {"scheduled_at": local_at(4, 14).isoformat()}, format="json")
        self.assertEqual(res.status_code, 404)


# ── Who sees what ──────────────────────────────────────────────────────

class VisibilityTests(LoopBase):
    def setUp(self):
        self.a = self.appt(learner=self.child_a, booked_by=self.parent, when=local_at(3, 10))
        self.b = self.appt(learner=self.child_b, booked_by=self.parent, when=local_at(3, 12))
        self.own = self.appt(learner=self.parent_self, booked_by=self.parent,
                             when=local_at(3, 14))
        for appt in (self.a, self.b):
            SessionReport.objects.create(appointment=appt, counselor=self.counselor,
                                         summary="s", is_published=True,
                                         published_at=timezone.now())

    def ids(self, path):
        return {r["id"] for r in self.client.get(path).data["results"]}

    def test_a_child_sees_only_their_own_sessions_and_reports(self):
        self.as_user(self.parent, self.child_a)
        self.assertEqual(self.ids(LIST), {self.a.id})
        self.assertEqual({r["appointment"] for r in
                          self.client.get(REPORTS).data["results"]}, {self.a.id})

    def test_the_parent_in_their_own_profile_sees_what_they_booked(self):
        self.as_user(self.parent, self.parent_self)
        self.assertEqual(self.ids(LIST), {self.a.id, self.b.id, self.own.id})

    def test_no_profile_in_context_is_the_whole_account(self):
        self.as_user(self.parent)
        self.assertEqual(self.ids(LIST), {self.a.id, self.b.id, self.own.id})

    def test_the_parent_can_manage_a_childs_session_they_booked(self):
        self.as_user(self.parent, self.parent_self)
        self.assertEqual(self.client.post(cancel(self.a.id), {}, format="json").status_code, 200)


# ── Suspension and expiry ──────────────────────────────────────────────

class SuspendTests(LoopBase):
    def test_suspending_cancels_future_sessions_and_tells_families(self):
        admin = User.objects.create_user(email="cl-admin@example.com", username="cladmin",
                                         password="x" * 14, is_staff=True)
        future = self.appt()
        pending = self.appt(status=Appointment.STATUS_PENDING, when=local_at(4, 11))
        past = self.appt(status=Appointment.STATUS_COMPLETED,
                         when=timezone.now() - timedelta(days=2))
        self.client.force_authenticate(admin)
        res = self.client.post(
            f"/api/counseling/admin/applications/{self.counselor.id}/action/",
            {"action": "suspend", "note": "test"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["cancelled_appointments"], 2)
        for appt, expected in ((future, "cancelled"), (pending, "cancelled"),
                               (past, "completed")):
            appt.refresh_from_db()
            self.assertEqual(appt.status, expected)
        self.assertEqual(len(self.notes(self.student, "counseling.cancelled")), 2)


class ExpiryTests(LoopBase):
    def test_an_unanswered_request_expires_before_its_start(self):
        stale = self.appt(status=Appointment.STATUS_PENDING,
                          when=timezone.now() + timedelta(minutes=40))
        fresh = self.appt(status=Appointment.STATUS_PENDING, when=local_at(3, 11))
        confirmed = self.appt(when=timezone.now() + timedelta(minutes=30))
        self.assertEqual(expire_stale_requests(), 1)
        for appt, expected in ((stale, "cancelled"), (fresh, "pending"),
                               (confirmed, "confirmed")):
            appt.refresh_from_db()
            self.assertEqual(appt.status, expected)
        self.assertEqual(len(self.notes(self.student, "counseling.expired")), 1)
        self.assertEqual(len(self.notes(self.cuser, "counseling.expired")), 1)


class PolicyCoverageTests(TestCase):
    def test_every_counselling_verb_has_a_policy_row(self):
        """A verb with no row falls back to the social default (email OFF),
        which is how approve/decline would have gone silent even once the
        call itself was fixed."""
        here = Path(__file__).resolve().parent
        used = set()
        for f in ("views.py", "tasks.py"):
            for line in (here / f).read_text().splitlines():
                if "verb" in line:
                    used |= set(re.findall(r'"(counseling\.[a-z_0-9]+)"', line))
        self.assertTrue(used)
        self.assertEqual(sorted(v for v in used if v not in P.POLICY), [])
