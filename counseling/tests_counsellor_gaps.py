"""Counsellor-side gaps filled 2026-12-10 (work/COUNSELLOR_TRACK.md §4).

  * Time off: whole local dates a counsellor is away. Those days leave the
    bookable slots, and booking or rescheduling into them is refused. Nothing
    already booked is cancelled — the clash is reported instead.
  * Counsellor reschedule: a CONFIRMED session moves to another open slot of
    the counsellor's, under exactly the rules the student's reschedule uses,
    and the student is notified. A PENDING request is not moved this way.
  * The counsellor's own slots, which must not depend on being listed.
"""

from datetime import timedelta

from counseling import services
from counseling.models import Appointment, CounselorTimeOff
from counseling.tests_core_loop import CREATE, LoopBase, local_at, resched

TIME_OFF = "/api/counseling/counselor/time-off/"
OWN_SLOTS = "/api/counseling/counselor/slots/"


def c_resched(a): return f"/api/counseling/counselor/appointments/{a}/reschedule/"


class TimeOffTests(LoopBase):
    def setUp(self):
        self.day = local_at(4, 11).date()

    def off(self):
        return CounselorTimeOff.objects.create(
            counselor=self.counselor, start_date=self.day, end_date=self.day)

    def test_a_day_off_leaves_the_bookable_slots(self):
        before = {s.date() for s in map(lambda x: x.astimezone(local_at(0, 0).tzinfo),
                                        services.bookable_slots(self.counselor, days=10))}
        self.assertIn(self.day, before)
        self.off()
        after = {s.astimezone(local_at(0, 0).tzinfo).date()
                 for s in services.bookable_slots(self.counselor, days=10)}
        self.assertNotIn(self.day, after)
        self.assertIn(self.day + timedelta(days=1), after)

    def test_booking_into_a_day_off_is_refused(self):
        self.set_approval(False)
        self.off()
        self.as_user(self.student)
        res = self.client.post(CREATE, {"counselor_id": self.counselor.id,
                                        "scheduled_at": local_at(4, 11).isoformat()},
                               format="json")
        self.assertEqual(res.status_code, 400, res.data)

    def test_student_cannot_reschedule_into_a_day_off(self):
        a = self.appt(when=local_at(2, 11))
        self.off()
        self.as_user(self.student)
        res = self.client.patch(resched(a.id), {"scheduled_at": local_at(4, 11).isoformat()},
                                format="json")
        self.assertEqual(res.status_code, 400, res.data)

    def test_add_list_delete_and_existing_bookings_are_reported_not_cancelled(self):
        a = self.appt(when=local_at(4, 11))
        self.as_user(self.cuser)
        res = self.client.post(TIME_OFF, {"start_date": self.day.isoformat(),
                                          "note": "Family wedding"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["end_date"], self.day.isoformat())
        self.assertEqual([c["id"] for c in res.data["clashes"]], [a.id])
        a.refresh_from_db()
        self.assertEqual(a.status, Appointment.STATUS_CONFIRMED)

        listed = self.client.get(TIME_OFF).data["results"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(self.client.delete(f"{TIME_OFF}{listed[0]['id']}/").status_code, 204)
        self.assertFalse(CounselorTimeOff.objects.exists())

    def test_bad_ranges_are_refused(self):
        self.as_user(self.cuser)
        past = (local_at(-2, 11)).date().isoformat()
        self.assertEqual(self.client.post(TIME_OFF, {"start_date": past},
                                          format="json").status_code, 400)
        backwards = {"start_date": self.day.isoformat(),
                     "end_date": (self.day - timedelta(days=1)).isoformat()}
        self.assertEqual(self.client.post(TIME_OFF, backwards, format="json").status_code, 400)
        self.assertEqual(self.client.post(TIME_OFF, {}, format="json").status_code, 400)

    def test_another_counsellors_time_off_cannot_be_deleted(self):
        t = self.off()
        self.as_user(self.student)
        self.assertEqual(self.client.delete(f"{TIME_OFF}{t.id}/").status_code, 403)
        self.assertTrue(CounselorTimeOff.objects.filter(pk=t.id).exists())


class CounsellorRescheduleTests(LoopBase):
    def test_counsellor_moves_a_confirmed_session_and_the_student_is_told(self):
        a = self.appt(when=local_at(3, 11))
        self.as_user(self.cuser)
        res = self.client.patch(c_resched(a.id), {"scheduled_at": local_at(3, 14).isoformat(),
                                                  "reason": "Clinic ran late"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        a.refresh_from_db()
        self.assertEqual(a.scheduled_at, local_at(3, 14))
        self.assertEqual(a.status, Appointment.STATUS_CONFIRMED)
        [n] = self.notes(self.student, "counseling.rescheduled")
        self.assertIn("Clinic ran late", n.body)

    def test_a_pending_request_is_not_moved_by_the_counsellor(self):
        a = self.appt(status=Appointment.STATUS_PENDING)
        self.as_user(self.cuser)
        res = self.client.patch(c_resched(a.id), {"scheduled_at": local_at(3, 14).isoformat()},
                                format="json")
        self.assertEqual(res.status_code, 400)

    def test_same_rules_as_booking_overlap_and_availability(self):
        a = self.appt(when=local_at(3, 11))
        self.appt(when=local_at(3, 14), learner=self.child_a, booked_by=self.parent)
        self.as_user(self.cuser)
        clash = self.client.patch(c_resched(a.id), {"scheduled_at": local_at(3, 14, 30).isoformat()},
                                  format="json")
        self.assertEqual(clash.status_code, 409)
        closed = self.client.patch(c_resched(a.id), {"scheduled_at": local_at(3, 20).isoformat()},
                                   format="json")
        self.assertEqual(closed.status_code, 400)

    def test_only_the_sessions_own_counsellor(self):
        a = self.appt()
        self.as_user(self.student)
        res = self.client.patch(c_resched(a.id), {"scheduled_at": local_at(3, 14).isoformat()},
                                format="json")
        self.assertEqual(res.status_code, 403)


class OwnSlotsTests(LoopBase):
    def test_unlisted_counsellor_still_sees_their_open_slots(self):
        self.counselor.is_listed = False
        self.counselor.save()
        self.as_user(self.cuser)
        res = self.client.get(OWN_SLOTS)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["slots"])
