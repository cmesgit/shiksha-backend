"""Seed verified users and a live instant session. Run after `migrate`.

`owner` (a student) and `controller` (a teacher, the session's host) are the
original pair. `student2` and `teacher2` exist for RC-016's other pairings —
`E2E_PAIR` in `run_linux.py` picks who owns the device and who asks for control.
"""
import json
import os
import sys
import uuid
from datetime import timedelta

sys.path.insert(0, os.environ["REPO"])
import django

django.setup()

from django.utils import timezone

from accounts.models import Role, User, UserRole
from global_settings.models import GlobalSettings
from sessions_app.models import GroupSession, GroupSessionParticipant

PASSWORD = "E2e-pass-123"

conf = GlobalSettings.load()
conf.collaboration_bindings_enabled = True
conf.collaboration_control_enabled = True
# RC-017: private file sending (run_transfers.py).
conf.collaboration_transfers_enabled = True
conf.live_recording_enabled = False
conf.save()

Role.objects.get_or_create(name="TEACHER")


def user(email, username, teacher=False):
    u, created = User.objects.get_or_create(username=username, defaults={"email": email})
    u.email = email
    u.is_verified = True
    u.set_password(PASSWORD)
    u.save()
    if teacher:
        UserRole.objects.get_or_create(
            user=u, role=Role.objects.get(name="TEACHER"), defaults={"is_active": True, "is_primary": True}
        )
        # Without an approved academy profile the account can only sign in as a learner, and the
        # teacher dashboard's group-session route (RequireTrack "academy") turns it away.
        from accounts.models import TeacherProfile
        TeacherProfile.objects.update_or_create(
            user=u, defaults={"is_approved": True, "teacher_type": "FACULTY", "academy_status": "approved"}
        )
    return u


owner = user("e2e-owner@example.test", "e2e_owner")
controller = user("e2e-controller@example.test", "e2e_controller", teacher=True)
student2 = user("e2e-student2@example.test", "e2e_student2")
teacher2 = user("e2e-teacher2@example.test", "e2e_teacher2", teacher=True)

now = timezone.now()
session, _ = GroupSession.objects.get_or_create(
    short_code="E2E001",
    defaults=dict(
        host=controller, subject_name="Physics", course_title="C10", topic="E2E session",
        scheduled_date=now.date(), scheduled_time=now.time().replace(microsecond=0),
        duration_minutes=120, status="live", session_type="instant",
        room_name="e2e-room-1", room_started_at=now,
    ),
)
session.status = "live"
session.room_started_at = now
# A previous `room_end` round may have pulled the room's deadline in; reseeding restores it.
session.cap_ends_at = None
session.save()
for member in (owner, student2, teacher2):
    GroupSessionParticipant.objects.get_or_create(session=session, user=member)

out = {
    "password": PASSWORD,
    "owner": {"id": str(owner.id), "email": owner.email},
    "controller": {"id": str(controller.id), "email": controller.email},
    "student2": {"id": str(student2.id), "email": student2.email},
    "teacher2": {"id": str(teacher2.id), "email": teacher2.email},
    "session": {"id": str(session.id), "kind": "group", "room_name": session.room_name},
}
with open(os.environ["SEED_OUT"], "w") as fh:
    json.dump(out, fh, indent=2)
print(json.dumps(out))
