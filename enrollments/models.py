"""Enrolment models.

A student asks to join a course (`EnrollmentRequest`: pending, approved or
rejected); once approved they get an `Enrollment`, optionally placed in a
batch. `Subscription` is time-boxed access to a course (`starts_at` to
`expires_at`).
"""
import uuid
from django.db import models
from django.conf import settings


class EnrollmentRequest(models.Model):
    STATUS_PENDING = "PENDING"
    STATUS_APPROVED = "APPROVED"
    STATUS_REJECTED = "REJECTED"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
    ]

    METHOD_UPI = "UPI"
    METHOD_BANK = "BANK"

    METHOD_CHOICES = [
        (METHOD_UPI, "UPI"),
        (METHOD_BANK, "Bank Transfer"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # The ACCOUNT that submitted / paid (kept for billing + audit).
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="enrollment_requests",
    )

    # The LEARNER who will actually get access. Nullable during the
    # migration window; backfilled to each account's default profile.
    learner_profile = models.ForeignKey(
        "accounts.LearnerProfile",
        on_delete=models.CASCADE,
        related_name="enrollment_requests",
        null=True,
        blank=True,
    )

    course = models.ForeignKey(
        "courses.Course",
        on_delete=models.PROTECT,
        related_name="enrollment_requests",
    )

    # The student's own batch preference, submitted at request time —
    # optional (a course may have no batches, or the student may not have
    # picked one). The admin reviewing the request can honor this or
    # override it explicitly; see AdminActionSerializer in serializers.py.
    batch = models.ForeignKey(
        "courses.Batch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="enrollment_requests",
    )

    amount_paid = models.PositiveIntegerField(help_text="Amount claimed by student, in paise")

    payment_method = models.CharField(max_length=10, choices=METHOD_CHOICES, default=METHOD_UPI)
    utr_number = models.CharField(max_length=30)
    payment_date = models.DateField()

    receipt = models.ImageField(upload_to="enrollment_receipts/%Y/%m/")

    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
    )

    admin_note = models.TextField(blank=True)

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_enrollment_requests",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-submitted_at"]
        indexes = [
            models.Index(fields=["status", "-submitted_at"]),
            models.Index(fields=["learner_profile", "status"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["learner_profile", "course"],
                condition=models.Q(status="PENDING"),
                name="unique_pending_request_per_learner_course",
            ),
        ]

    def __str__(self):
        return f"{self.user.email} → {self.course.title} [{self.status}]"


class Enrollment(models.Model):
    STATUS_ACTIVE = "ACTIVE"
    STATUS_REVOKED = "REVOKED"

    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Active"),
        (STATUS_REVOKED, "Revoked"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="enrollments",
    )

    learner_profile = models.ForeignKey(
        "accounts.LearnerProfile",
        on_delete=models.CASCADE,
        related_name="enrollments",
        null=True,
        blank=True,
    )

    course = models.ForeignKey(
        "courses.Course",
        on_delete=models.CASCADE,
        related_name="enrollments",
    )

    # The batch (cohort) this enrollment belongs to. SET_NULL so deleting a
    # batch detaches its students rather than removing them. related_name
    # "enrollments" is what Batch.seats_taken / Batch.is_full and the admin
    # seat count rely on.
    batch = models.ForeignKey(
        "courses.Batch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="enrollments",
    )

    # Legacy free-text code. Kept in sync with batch.code for backward-compat
    # (old rosters filtered on this). Prefer `batch` for all new code.
    batch_code = models.CharField(max_length=30, null=True, blank=True)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
    )

    enrolled_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("learner_profile", "course")
        indexes = [
            models.Index(fields=["learner_profile", "course"]),
            models.Index(fields=["status"]),
            models.Index(fields=["batch", "status"], name="enroll_batch_status_idx"),
        ]

    def __str__(self):
        return f"{self.user.email} → {self.course.title}"


class Subscription(models.Model):
    STATUS_ACTIVE = "ACTIVE"
    STATUS_EXPIRED = "EXPIRED"
    STATUS_CANCELLED = "CANCELLED"

    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Active"),
        (STATUS_EXPIRED, "Expired"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="subscriptions",
    )

    learner_profile = models.ForeignKey(
        "accounts.LearnerProfile",
        on_delete=models.CASCADE,
        related_name="subscriptions",
        null=True,
        blank=True,
    )

    course = models.ForeignKey(
        "courses.Course",
        on_delete=models.CASCADE,
        related_name="subscriptions",
    )

    starts_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
    )

    source_request = models.ForeignKey(
        EnrollmentRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subscriptions",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-expires_at"]
        indexes = [
            models.Index(fields=["learner_profile", "course", "status"]),
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self):
        return f"{self.user.email} → {self.course.title} [{self.status} until {self.expires_at:%Y-%m-%d}]"

    @property
    def is_currently_active(self):
        from django.utils import timezone
        return self.status == self.STATUS_ACTIVE and self.expires_at > timezone.now()
