# PLACEMENT: backend/backend/counseling/models.py   (NEW FILE)
# DEPLOY:    /app/shiksha-backend/counseling/models.py
#
# Career-counseling app built on the EXISTING account system — no second
# login, no parallel profile stack:
#
#   • A counselor is another role on the same account (Role "COUNSELOR",
#     seeded by migration 0002), exactly like teacher/learner today.
#   • The student in every flow is a LearnerProfile — which means a parent
#     books for a child by using the dependent profile. The counseling
#     doc's "Parent Accounts" phase-2 feature is free.
#   • CounselingIntake only adds what LearnerProfile doesn't already have
#     (career interests, industry, goals, skills). Class/stream/board/
#     gender/age come from the LearnerProfile itself.
#   • Matching is rule-based (services.match_counselors) per the MVP spec:
#     specialization ∩ interests, stream affinity, language, then rating.
#   • Notifications ride the site-wide notifications app (verbs
#     "counseling.*"), email included for bookings and reports.
#   • Video sessions are external links (Meet/Zoom/Jitsi per the spec) on
#     Appointment.meeting_link; in-app counseling chat is a follow-up.

from datetime import timedelta

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


# =====================================================
# Specializations (matching vocabulary)
# =====================================================

class Specialization(models.Model):
    """What counselors offer AND what students pick as career interests —
    one shared vocabulary so matching is a simple set intersection.
    Seeded by migration 0002; admins can add more in Django admin."""

    name = models.CharField(max_length=80, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


# =====================================================
# Counselor profile (mirrors the TeacherProfile pattern)
# =====================================================

class CounselorProfile(models.Model):
    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_SUSPENDED = "suspended"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending review"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_SUSPENDED, "Suspended"),
    ]

    EXPERIENCE_CHOICES = [
        ("lt1", "Less than 1 year"),
        ("1_3", "1-3 years"),
        ("3_5", "3-5 years"),
        ("5_10", "5-10 years"),
        ("10plus", "10+ years"),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="counselor_profile",
    )

    display_name = models.CharField(max_length=120)
    # SMS-reachable mobile for booking/cancellation SMS + reminders
    # (notifications.phone.phone_for_user). Optional — blank until the
    # counselor application/profile form collects it; SMS is skipped
    # (SmsLog "skipped") when empty.
    phone = models.CharField(max_length=20, blank=True, default="")
    photo = models.ImageField(upload_to="counselors/photos/", null=True, blank=True)
    bio = models.TextField(blank=True, default="")
    qualifications = models.TextField(blank=True, default="")
    certifications = models.TextField(blank=True, default="")
    approach = models.TextField(
        blank=True, default="",
        help_text="Counseling approach shown on the public profile.",
    )
    years_experience = models.CharField(
        max_length=10, choices=EXPERIENCE_CHOICES, blank=True, default=""
    )
    # Comma-separated language names ("English, Hindi, Mizo") — same
    # convention as elsewhere in the project; matching splits on commas.
    languages = models.CharField(max_length=200, blank=True, default="")
    specializations = models.ManyToManyField(
        Specialization, blank=True, related_name="counselors"
    )

    session_duration_minutes = models.PositiveIntegerField(default=45)

    # Rating denormalised for the directory. Written ONLY by
    # recalc_counselor_rating() at the bottom of this file, which recomputes
    # from the SessionReview table on every review write/delete. Never
    # increment these directly — a counter drifts silently on edit/delete.
    avg_rating = models.DecimalField(max_digits=3, decimal_places=2, default=0)
    rating_count = models.PositiveIntegerField(default=0)

    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True
    )
    is_listed = models.BooleanField(
        default=True,
        help_text="Approved counselors can be temporarily hidden from the directory.",
    )
    review_note = models.CharField(max_length=300, blank=True, default="")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="reviewed_counselor_profiles",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.display_name} ({self.status})"

    @property
    def is_bookable(self):
        return self.status == self.STATUS_APPROVED and self.is_listed

    def language_list(self):
        return [x.strip() for x in (self.languages or "").split(",") if x.strip()]


class AvailabilitySlot(models.Model):
    """Weekly recurring availability window (counselor's local schedule).
    Concrete bookable datetimes are materialised by services.bookable_slots
    for the next N days, minus already-booked appointments."""

    WEEKDAYS = [
        (0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"),
        (4, "Friday"), (5, "Saturday"), (6, "Sunday"),
    ]

    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="availability"
    )
    weekday = models.PositiveSmallIntegerField(choices=WEEKDAYS)
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["weekday", "start_time"]
        constraints = [
            models.CheckConstraint(
                name="availability_start_before_end",
                condition=models.Q(start_time__lt=models.F("end_time")),
            ),
        ]

    def __str__(self):
        return f"{self.counselor.display_name}: {self.get_weekday_display()} {self.start_time}–{self.end_time}"


class CounselorTimeOff(models.Model):
    """Whole days a counsellor is away (inclusive range, local dates).

    Weekly windows alone could not say "not next Tuesday": the only way to
    skip one day was to delete that weekday's window and remember to add it
    back. A time-off range removes those dates from bookable slots and
    refuses bookings/reschedules into them. It never cancels anything already
    booked — the console lists those clashes so the counsellor decides.
    """

    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="time_off"
    )
    start_date = models.DateField()
    end_date = models.DateField()
    note = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["start_date"]
        constraints = [
            models.CheckConstraint(
                name="time_off_start_not_after_end",
                condition=models.Q(start_date__lte=models.F("end_date")),
            ),
        ]

    def __str__(self):
        return f"{self.counselor.display_name}: off {self.start_date}–{self.end_date}"


# =====================================================
# Student intake (only the fields LearnerProfile lacks)
# =====================================================

class CounselingIntake(models.Model):
    """Career-side onboarding for ONE learner profile. Class, stream,
    board, gender, DOB, location already live on the LearnerProfile —
    do not duplicate them here."""

    WORK_ENV_CHOICES = [
        ("office", "Office / corporate"),
        ("field", "Field work / outdoors"),
        ("remote", "Remote / online"),
        ("creative", "Creative studio"),
        ("research", "Research / academia"),
        ("public", "Public service / government"),
        ("entrepreneur", "Own business / startup"),
        ("mixed", "Mixed / not sure yet"),
    ]

    learner_profile = models.OneToOneField(
        "accounts.LearnerProfile",
        on_delete=models.CASCADE,
        related_name="counseling_intake",
    )

    career_interests = models.ManyToManyField(
        Specialization, blank=True, related_name="interested_learners"
    )
    preferred_industry = models.CharField(max_length=150, blank=True, default="")
    work_environment = models.CharField(
        max_length=20, choices=WORK_ENV_CHOICES, blank=True, default=""
    )
    long_term_goals = models.TextField(blank=True, default="")
    short_term_goals = models.TextField(blank=True, default="")
    # Comma-separated from the spec's fixed list (Communication, Leadership,
    # Programming, Creativity, Design, Mathematics, Writing, Public
    # Speaking, Problem Solving) — free additions allowed.
    skills = models.CharField(max_length=400, blank=True, default="")
    languages = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Languages the student is comfortable being counseled in.",
    )
    favorite_subjects = models.CharField(max_length=300, blank=True, default="")

    # ── Workflow v3 §6 "Step 0", asked of everyone before the level-specific
    # steps. All four are nullable/blank so every intake written before this
    # existed still loads and still matches.

    AUDIENCE_CHOICES = [
        ("self", "Myself"), ("child", "My child"),
        ("sibling", "My sibling"), ("other", "Someone else"),
    ]
    # Who the assessment is about. Drives second-person vs third-person
    # wording on the report ("what this means for you" / "for your child").
    audience = models.CharField(
        max_length=10, choices=AUDIENCE_CHOICES, blank=True, default=""
    )

    LEVEL_CHOICES = [
        ("6-8", "Class 6–8"), ("9-10", "Class 9–10"), ("11-12", "Class 11–12"),
        ("diploma", "Diploma"), ("ug", "Undergraduate"),
        ("graduate", "Graduate"), ("working", "Working professional"),
    ]
    # Which level-specific step set the wizard ran. Blank means a pre-v3
    # intake; read `effective_level` instead of this field directly.
    level = models.CharField(
        max_length=10, choices=LEVEL_CHOICES, blank=True, default=""
    )

    # Multi-select, so a list rather than a choice field: "India", "Abroad",
    # "Unsure" in any combination. Abroad-only short-circuits the wizard —
    # abroad guidance is not built yet (§6 "Abroad gate").
    location_preference = models.JSONField(default=list, blank=True)

    # Multi-select from §6's fixed list (choose a career path / switch stream
    # or course / prepare for entrance exams / shortlist colleges & courses /
    # general guidance).
    help_needed = models.JSONField(default=list, blank=True)

    # The seven level step sets ask ~20 different questions between them and
    # almost all are free text or chip lists that no query ever filters on.
    # A column each would mean a migration every time the spec reworded a
    # question, for no gain. Anything matching actually RUNS on —
    # career_interests, skills, languages, work_environment — stays a real
    # column above.
    level_answers = models.JSONField(default=dict, blank=True)

    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Intake: {self.learner_profile.display_name}"

    @property
    def is_complete(self):
        return self.completed_at is not None

    @property
    def effective_level(self):
        """The wizard level, falling back to one derived from the learner's
        class. Intakes written before `level` existed have none, and the
        report would otherwise have no stage to reason about."""
        if self.level:
            return self.level
        cls = str(getattr(self.learner_profile, "current_class", "") or "").strip()
        if cls in {"6", "7", "8"}:
            return "6-8"
        if cls in {"9", "10"}:
            return "9-10"
        if cls in {"11", "12"}:
            return "11-12"
        return ""

    @property
    def is_abroad_only(self):
        """Abroad selected and nothing else. The wizard hides the remaining
        questions in this case, so there is no India-focused report to
        generate — callers should offer the counsellor/guides exits rather
        than an empty path."""
        prefs = {str(x).lower() for x in (self.location_preference or [])}
        return prefs == {"abroad"}

    def skill_list(self):
        return [x.strip() for x in (self.skills or "").split(",") if x.strip()]

    def language_list(self):
        return [x.strip() for x in (self.languages or "").split(",") if x.strip()]


# =====================================================
# Appointments
# =====================================================

class Appointment(models.Model):
    # PENDING exists only when GlobalSettings.counselling_booking_requires_approval
    # is ON. With the flag off — the default — bookings are created CONFIRMED
    # exactly as before and no row ever reaches this state. Adding the choice
    # is additive: nothing existing can be pending.
    STATUS_PENDING = "pending"
    STATUS_REJECTED = "rejected"
    STATUS_CONFIRMED = "confirmed"
    STATUS_COMPLETED = "completed"
    STATUS_CANCELLED = "cancelled"
    STATUS_NO_SHOW = "no_show"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending approval"),
        (STATUS_CONFIRMED, "Confirmed"),
        (STATUS_REJECTED, "Declined by counsellor"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_NO_SHOW, "No-show"),
    ]

    # WHO the session is for (can be a dependent) and WHO booked it
    # (the account holder — a parent booking for a child).
    learner_profile = models.ForeignKey(
        "accounts.LearnerProfile",
        on_delete=models.CASCADE,
        related_name="counseling_appointments",
    )
    booked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="booked_counseling_appointments",
    )
    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="appointments"
    )

    scheduled_at = models.DateTimeField(db_index=True)
    duration_minutes = models.PositiveIntegerField(default=45)

    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_CONFIRMED, db_index=True
    )
    # External video link per the spec (Meet / Zoom / Jitsi). Counselor
    # sets or updates it; students see it on confirmed appointments.
    meeting_link = models.URLField(blank=True, default="")
    # First time each side entered the in-app room (decision D1). Written
    # once by the join endpoints; read by the console to tell "the student
    # never came" from "nobody came", and by the student card for "your
    # counsellor is in the room".
    counselor_joined_at = models.DateTimeField(null=True, blank=True)
    student_joined_at = models.DateTimeField(null=True, blank=True)

    student_note = models.CharField(
        max_length=500, blank=True, default="",
        help_text="What the student wants to discuss (shown to the counselor).",
    )
    cancel_reason = models.CharField(max_length=300, blank=True, default="")
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="cancelled_counseling_appointments",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-scheduled_at"]
        indexes = [
            models.Index(fields=["counselor", "scheduled_at"]),
            models.Index(fields=["status", "scheduled_at"]),
        ]

    def __str__(self):
        return f"{self.learner_profile.display_name} × {self.counselor.display_name} @ {self.scheduled_at:%d %b %Y %H:%M}"

    @property
    def end_at(self):
        return self.scheduled_at + timedelta(minutes=self.duration_minutes)

    @property
    def is_upcoming(self):
        return self.status == self.STATUS_CONFIRMED and self.scheduled_at >= timezone.now()


# =====================================================
# Career assessment
# =====================================================

class AssessmentTemplate(models.Model):
    """The structured career assessment. `sections` is an ordered list of
    {key, title, questions: [{key, label, type: text|textarea|choices|multi,
    options?}]} — migration 0002 seeds the default template from the spec
    (Personal Interests · Academic Background · Skills · Career Aspirations
    · Strengths · Challenges). Editable in Django admin without deploys."""

    name = models.CharField(max_length=120, unique=True)
    sections = models.JSONField(default=list)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class AssessmentResponse(models.Model):
    STATUS_DRAFT = "draft"
    STATUS_SUBMITTED = "submitted"
    STATUS_CHOICES = [(STATUS_DRAFT, "Draft"), (STATUS_SUBMITTED, "Submitted")]

    appointment = models.OneToOneField(
        Appointment, on_delete=models.CASCADE, related_name="assessment"
    )
    learner_profile = models.ForeignKey(
        "accounts.LearnerProfile",
        on_delete=models.CASCADE,
        related_name="counseling_assessments",
    )
    template = models.ForeignKey(AssessmentTemplate, on_delete=models.PROTECT)
    # {question_key: answer} — flat map keyed by the template's question keys.
    answers = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Assessment for appointment {self.appointment_id} ({self.status})"


# =====================================================
# Session notes (counselor-private) & reports (student-visible)
# =====================================================

class SessionNote(models.Model):
    """Private working notes. NEVER exposed to students — only the owning
    counselor (and Django admin) can read them."""

    appointment = models.ForeignKey(
        Appointment, on_delete=models.CASCADE, related_name="notes"
    )
    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="session_notes"
    )
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"Note on appointment {self.appointment_id}"


class SessionReport(models.Model):
    """The deliverable the student receives after a session. Draft until
    published; publishing notifies the student (bell + email)."""

    appointment = models.OneToOneField(
        Appointment, on_delete=models.CASCADE, related_name="report"
    )
    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="reports"
    )
    summary = models.TextField(blank=True, default="")
    recommendations = models.TextField(blank=True, default="")
    next_steps = models.TextField(
        blank=True, default="",
        help_text="Recommended next steps / follow-up plan.",
    )
    attachment = models.FileField(
        upload_to="counselors/reports/", null=True, blank=True
    )
    is_published = models.BooleanField(default=False)
    published_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Report for appointment {self.appointment_id}"


class SessionReview(models.Model):
    """A student's rating of a completed session (workflow §8, §11-Reviews).

    This is the table that makes CounselorProfile.avg_rating mean something.
    Before it existed, avg_rating and rating_count were declared, serialized
    and sorted on but written by NO code path anywhere in the repo — so
    PublicStatsView always reported 0.0, the directory's
    order_by("-avg_rating") was a no-op, and the match ranker's rating
    tie-break never broke a tie.

    One review per appointment: the appointment already identifies both the
    student and the counsellor, so a OneToOne is the constraint rather than
    something to enforce in a view.
    """

    appointment = models.OneToOneField(
        Appointment, on_delete=models.CASCADE, related_name="review"
    )
    # Denormalised so the counsellor's review list and the rating recompute
    # are one query each, not a join through appointment on every read.
    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="reviews"
    )
    rating = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    comment = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.rating}★ for appointment {self.appointment_id}"

    def save(self, *args, **kwargs):
        # Keep the denormalised counselor honest — it must always be the
        # appointment's, never whatever a caller passed.
        self.counselor_id = self.appointment.counselor_id
        super().save(*args, **kwargs)
        recalc_counselor_rating(self.counselor_id)

    def delete(self, *args, **kwargs):
        counselor_id = self.counselor_id
        super().delete(*args, **kwargs)
        recalc_counselor_rating(counselor_id)


def recalc_counselor_rating(counselor_id):
    """Recompute a counsellor's aggregate from the reviews table.

    Recomputed, never incremented: an incrementing counter drifts the first
    time a review is edited or deleted, and there is no way to notice. This
    is the ONLY place avg_rating / rating_count are written.
    """
    from django.db.models import Avg as _Avg, Count as _Count

    agg = SessionReview.objects.filter(counselor_id=counselor_id).aggregate(
        avg=_Avg("rating"), n=_Count("id"),
    )
    CounselorProfile.objects.filter(pk=counselor_id).update(
        avg_rating=round(agg["avg"] or 0, 2),
        rating_count=agg["n"] or 0,
    )


# Career-guidance content library — additive module, imported here so
# `manage.py makemigrations counseling` sees it as part of this app
# rather than a separate one. See guide_models.py for why it isn't in
# `content` instead.
from .guide_models import CareerGuide, GuideChapter, GuideSection, GuideReadingProgress  # noqa: E402,F401


class CaseMessage(models.Model):
    """A message between a counsellor and one learner (decision D2).

    Case-scoped, not a DM: the thread is the (counsellor, learner profile)
    PAIR, and it is only writable while they have a live booking — pending
    or confirmed — or completed one in the last MESSAGING_AFTERCARE_DAYS.
    Outside that it stays readable and refuses new posts. See
    counseling/messaging.py for the rule.

    Deliberately NOT built on the `chat` app: chat.Participant only knows
    LEARNER/TEACHER identities, a pure counsellor has neither, and the
    teacher app's chat route sits behind ProtectedTeacherRoute. Adding a
    third identity kind there touches a dozen two-track call sites.
    """

    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="case_messages")
    learner_profile = models.ForeignKey(
        "accounts.LearnerProfile", on_delete=models.CASCADE,
        related_name="counseling_messages")
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="+")
    from_counselor = models.BooleanField()
    body = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["counselor", "learner_profile", "created_at"])]

    def __str__(self):
        who = "counsellor" if self.from_counselor else "student"
        return f"{self.counselor_id}/{self.learner_profile_id} {who}: {self.body[:40]}"


class CounsellingLead(models.Model):
    """An admissions enquiry handed to a counsellor (Phase 6, decision D4).

    "Talk to a counsellor" falls back to a lead form while no counsellor is
    live; those land as `content.ContactMessage` rows with topic=admissions,
    which nobody but an admin ever saw. An admin assigns one here and the
    counsellor is told (bell + email) with the visitor's contact details.

    One row per enquiry: re-assigning moves it, it does not fan out. Kept in
    this app rather than as a column on ContactMessage so `content` does not
    grow a dependency on `counseling`.
    """

    contact = models.OneToOneField(
        "content.ContactMessage", on_delete=models.CASCADE,
        related_name="counselling_lead")
    counselor = models.ForeignKey(
        CounselorProfile, on_delete=models.CASCADE, related_name="leads")
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    note = models.CharField(max_length=300, blank=True, default="")
    assigned_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-assigned_at"]

    def __str__(self):
        return f"Lead {self.contact_id} → {self.counselor_id}"
