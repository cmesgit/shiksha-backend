"""Counselling Phase 6 — admin oversight (work/COUNSELLING_FLOW_PLAN.md §4).

  * The sessions list shows every status, paginated (the old list returned
    the first 200 rows and stopped).
  * An admin can open one session and see its PUBLISHED report — never a
    draft, never the counsellor's private notes.
  * An admin can cancel a pending/confirmed session with a reason; the
    student and the counsellor are both told.
  * An admin can move an upcoming session to another approved counsellor
    who is free at that time; the student, the new and the old counsellor
    are all told.
  * An admissions contact enquiry can be assigned to a counsellor (D4), who
    is told with the visitor's contact details.
  * The approval flag is writable through the admin settings endpoint.
"""

from datetime import time

from django.contrib.auth import get_user_model
from django.utils import timezone

from content.models import ContactMessage
from counseling.models import (
    Appointment, AvailabilitySlot, CounsellingLead,
    CounselorProfile, CounselorTimeOff, SessionNote, SessionReport,
)
from counseling.tests_core_loop import LoopBase, local_at

User = get_user_model()

LIST = "/api/counseling/admin/appointments/"


def detail(a): return f"{LIST}{a}/"
def cancel(a): return f"{LIST}{a}/cancel/"
def reassign(a): return f"{LIST}{a}/reassign/"
def assign_lead(c): return f"/api/counseling/admin/leads/{c}/assign/"


class AdminBase(LoopBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = User.objects.create_user(
            email="ao-admin@example.com", username="aoadmin",
            password="x" * 14, is_staff=True)
        cls.cuser2 = User.objects.create_user(
            email="ao-counsellor2@example.com", username="aocounsellor2",
            password="x" * 14)
        cls.counselor2 = CounselorProfile.objects.create(
            user=cls.cuser2, display_name="Ravi Nair",
            status=CounselorProfile.STATUS_APPROVED, is_listed=True)
        for wd in range(7):
            AvailabilitySlot.objects.create(
                counselor=cls.counselor2, weekday=wd,
                start_time=time(9, 0), end_time=time(18, 0))

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.admin)


class SessionsListTests(AdminBase):
    def test_every_status_is_listed_and_filterable(self):
        for i, st in enumerate([Appointment.STATUS_PENDING, Appointment.STATUS_REJECTED,
                                Appointment.STATUS_CONFIRMED]):
            self.appt(status=st, when=local_at(3 + i, 11))
        res = self.client.get(LIST)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["count"], 3)
        self.assertEqual(res.data["stats"]["pending"], 1)
        for st in ("pending", "rejected"):
            with self.subTest(st=st):
                rows = self.client.get(LIST, {"status": st}).data["results"]
                self.assertEqual([r["status"] for r in rows], [st])

    def test_pagination_reaches_past_the_old_200_cap(self):
        base = local_at(1, 9)
        Appointment.objects.bulk_create([
            Appointment(learner_profile=self.learner, booked_by=self.student,
                        counselor=self.counselor, duration_minutes=45,
                        status=Appointment.STATUS_COMPLETED,
                        scheduled_at=base - timezone.timedelta(days=i))
            for i in range(205)])
        first = self.client.get(LIST, {"page_size": 200}).data
        self.assertEqual(first["count"], 205)
        self.assertEqual(first["num_pages"], 2)
        self.assertEqual(len(first["results"]), 200)
        second = self.client.get(LIST, {"page_size": 200, "page": 2}).data
        self.assertEqual(second["page"], 2)
        self.assertEqual(len(second["results"]), 5)
        seen = {r["id"] for r in first["results"]} | {r["id"] for r in second["results"]}
        self.assertEqual(len(seen), 205)

    def test_page_and_size_are_clamped(self):
        self.appt()
        d = self.client.get(LIST, {"page": 99, "page_size": 5000}).data
        self.assertEqual(d["page"], 1)
        self.assertEqual(d["page_size"], 200)
        self.assertEqual(self.client.get(LIST, {"page": "x"}).data["page"], 1)

    def test_not_for_non_admins(self):
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.get(LIST).status_code, 403)


class DetailAndReportTests(AdminBase):
    def test_published_report_is_shown_draft_and_notes_are_not(self):
        a = self.appt(status=Appointment.STATUS_COMPLETED, when=local_at(-2, 11))
        SessionNote.objects.create(appointment=a, counselor=self.counselor,
                                   content="PRIVATE note")
        r = SessionReport.objects.create(appointment=a, counselor=self.counselor,
                                         summary="Draft summary")
        res = self.client.get(detail(a.id))
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.data["report"])
        self.assertNotIn("PRIVATE", str(res.data))

        r.is_published = True
        r.published_at = timezone.now()
        r.save()
        res = self.client.get(detail(a.id))
        self.assertEqual(res.data["report"]["summary"], "Draft summary")
        self.assertNotIn("PRIVATE", str(res.data))

    def test_missing_appointment_404s(self):
        self.assertEqual(self.client.get(detail(99999)).status_code, 404)


class AdminCancelTests(AdminBase):
    def test_cancel_confirmed_tells_both_sides(self):
        a = self.appt()
        res = self.client.post(cancel(a.id), {"reason": "Counsellor unwell"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        a.refresh_from_db()
        self.assertEqual(a.status, Appointment.STATUS_CANCELLED)
        self.assertEqual(a.cancelled_by, self.admin)
        [s] = self.notes(self.student, "counseling.cancelled")
        [c] = self.notes(self.cuser, "counseling.cancelled")
        self.assertIn("Counsellor unwell", s.body)
        self.assertIn("Counsellor unwell", c.body)

    def test_cancel_pending_request(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        res = self.client.post(cancel(a.id), {"reason": "Duplicate"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("request", self.notes(self.student, "counseling.cancelled")[0].body)

    def test_reason_required_and_final_states_refused(self):
        a = self.appt()
        self.assertEqual(self.client.post(cancel(a.id), {}, format="json").status_code, 400)
        done = self.appt(status=Appointment.STATUS_COMPLETED, when=local_at(-2, 11))
        res = self.client.post(cancel(done.id), {"reason": "x"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.notes(self.student, "counseling.cancelled"), [])

    def test_non_admin_cannot_cancel_this_way(self):
        a = self.appt()
        self.client.force_authenticate(self.cuser)
        res = self.client.post(cancel(a.id), {"reason": "x"}, format="json")
        self.assertEqual(res.status_code, 403)


class AdminReassignTests(AdminBase):
    def test_reassign_keeps_time_and_status_and_tells_three_people(self):
        a = self.appt(when=local_at(3, 11))
        a.meeting_link = "https://meet.example.com/old"
        a.save()
        res = self.client.post(reassign(a.id), {"counselor_id": self.counselor2.id,
                                                "reason": "Language match"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        a.refresh_from_db()
        self.assertEqual(a.counselor, self.counselor2)
        self.assertEqual(a.status, Appointment.STATUS_CONFIRMED)
        self.assertEqual(a.scheduled_at, local_at(3, 11))
        self.assertEqual(a.meeting_link, "")
        [s] = self.notes(self.student, "counseling.reassigned")
        self.assertIn("Ravi Nair", s.title)
        self.assertIn("Language match", s.body)
        self.assertEqual(len(self.notes(self.cuser2, "counseling.reassigned")), 1)
        self.assertEqual(len(self.notes(self.cuser, "counseling.reassigned")), 1)

    def test_a_pending_request_stays_pending_for_the_new_counsellor(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        self.client.post(reassign(a.id), {"counselor_id": self.counselor2.id}, format="json")
        a.refresh_from_db()
        self.assertEqual(a.status, Appointment.STATUS_PENDING)
        [n] = self.notes(self.cuser2, "counseling.reassigned")
        self.assertIn("New request", n.title)

    def test_target_must_be_free_under_booking_rules(self):
        a = self.appt(when=local_at(3, 11))
        Appointment.objects.create(
            learner_profile=self.child_a, booked_by=self.parent, counselor=self.counselor2,
            scheduled_at=local_at(3, 11, 30), duration_minutes=45,
            status=Appointment.STATUS_CONFIRMED)
        res = self.client.post(reassign(a.id), {"counselor_id": self.counselor2.id}, format="json")
        self.assertEqual(res.status_code, 409, res.data)

        b = self.appt(when=local_at(4, 11), learner=self.child_b, booked_by=self.parent)
        CounselorTimeOff.objects.create(counselor=self.counselor2,
                                        start_date=local_at(4, 11).date(),
                                        end_date=local_at(4, 11).date())
        res = self.client.post(reassign(b.id), {"counselor_id": self.counselor2.id}, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((a.counselor_id, b.counselor_id), (self.counselor.id,) * 2)
        self.assertEqual(self.notes(self.student, "counseling.reassigned"), [])

    def test_refusals(self):
        a = self.appt()
        same = self.client.post(reassign(a.id), {"counselor_id": self.counselor.id}, format="json")
        self.assertEqual(same.status_code, 400)
        self.counselor2.status = CounselorProfile.STATUS_SUSPENDED
        self.counselor2.save()
        susp = self.client.post(reassign(a.id), {"counselor_id": self.counselor2.id}, format="json")
        self.assertEqual(susp.status_code, 400)
        self.assertEqual(self.client.post(reassign(a.id), {}, format="json").status_code, 400)
        past = self.appt(when=local_at(-1, 11), learner=self.child_a, booked_by=self.parent)
        self.counselor2.status = CounselorProfile.STATUS_APPROVED
        self.counselor2.save()
        started = self.client.post(reassign(past.id), {"counselor_id": self.counselor2.id},
                                   format="json")
        self.assertEqual(started.status_code, 400)
        done = self.appt(status=Appointment.STATUS_CANCELLED, when=local_at(5, 11))
        self.assertEqual(self.client.post(reassign(done.id), {"counselor_id": self.counselor2.id},
                                          format="json").status_code, 400)


class LeadAssignTests(AdminBase):
    def enquiry(self, topic=ContactMessage.Topic.ADMISSIONS):
        return ContactMessage.objects.create(
            name="Lalthansangi", email="visitor@example.com", phone="+919800000000",
            role=ContactMessage.Role.PARENT, topic=topic,
            message="Which colleges for B.Sc nursing?", consented_at=timezone.now())

    def test_assign_tells_the_counsellor_with_contact_details(self):
        c = self.enquiry()
        res = self.client.post(assign_lead(c.id), {"counselor_id": self.counselor.id,
                                                   "note": "Call after 5pm"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        c.refresh_from_db()
        self.assertEqual(c.status, ContactMessage.Status.IN_PROGRESS)
        self.assertEqual(c.counselling_lead.counselor, self.counselor)
        [n] = self.notes(self.cuser, "counseling.lead_assigned")
        self.assertIn("+919800000000", n.body)
        self.assertIn("B.Sc nursing", n.body)
        self.assertIn("Call after 5pm", n.body)

        # The counsellor can list it; another counsellor can't see it.
        self.client.force_authenticate(self.cuser)
        rows = self.client.get("/api/counseling/counselor/leads/").data["results"]
        self.assertEqual([r["contact_id"] for r in rows], [c.id])
        self.client.force_authenticate(self.cuser2)
        self.assertEqual(self.client.get("/api/counseling/counselor/leads/").data["results"], [])

    def test_reassigning_moves_not_duplicates_and_shows_in_the_contact_list(self):
        c = self.enquiry()
        self.client.post(assign_lead(c.id), {"counselor_id": self.counselor.id}, format="json")
        again = self.client.post(assign_lead(c.id), {"counselor_id": self.counselor.id},
                                 format="json")
        self.assertEqual(again.status_code, 400)
        moved = self.client.post(assign_lead(c.id), {"counselor_id": self.counselor2.id},
                                 format="json")
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(CounsellingLead.objects.filter(contact=c).count(), 1)
        self.assertEqual(len(self.notes(self.cuser2, "counseling.lead_assigned")), 1)

        rows = self.client.get("/api/content/admin/forms/contact/").data["results"]
        self.assertEqual(rows[0]["counselling_lead"]["counselor_name"], "Ravi Nair")

    def test_only_admissions_and_only_approved_counsellors(self):
        support = self.enquiry(topic=ContactMessage.Topic.SUPPORT)
        res = self.client.post(assign_lead(support.id), {"counselor_id": self.counselor.id},
                               format="json")
        self.assertEqual(res.status_code, 400)
        c = self.enquiry()
        self.counselor2.status = CounselorProfile.STATUS_PENDING
        self.counselor2.save()
        res = self.client.post(assign_lead(c.id), {"counselor_id": self.counselor2.id},
                               format="json")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(CounsellingLead.objects.exists())
        self.assertEqual(self.client.post(assign_lead(99999), {"counselor_id": 1},
                                          format="json").status_code, 404)

    def test_not_for_non_admins(self):
        c = self.enquiry()
        self.client.force_authenticate(self.cuser)
        res = self.client.post(assign_lead(c.id), {"counselor_id": self.counselor.id},
                               format="json")
        self.assertEqual(res.status_code, 403)


class ApprovalFlagSettingTests(AdminBase):
    def test_admin_settings_patch_flips_the_flag(self):
        from global_settings.models import GlobalSettings
        res = self.client.patch("/api/admin/settings/",
                                {"counselling_booking_requires_approval": True},
                                format="json")
        self.assertEqual(res.status_code, 200, getattr(res, "data", res))
        self.assertTrue(res.data["counselling_booking_requires_approval"])
        self.assertTrue(GlobalSettings.objects.first().counselling_booking_requires_approval)
