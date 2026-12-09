"""Course catalogue models.

`Board` and `CourseCategory` group courses for the navbar and catalogue.
A `Course` has `Subject`s, a subject has `Chapter`s, and students are placed
in a `Batch`. `TeachingAssignment` says which teacher teaches which subject,
for the whole course or for one batch; every teacher-side screen scopes
through it.
"""
import uuid
from django.core.exceptions import ValidationError
from django.db import models
from django.conf import settings
from django.utils.text import slugify
from imagekit.models import ProcessedImageField
from imagekit.processors import ResizeToFill


class CourseCategory(models.Model):
    GROUP_BOARDS = "boards"
    GROUP_SCHOOL = "class8-12"
    GROUP_COMPETITIVE = "competitive"
    GROUP_CHOICES = [
        (GROUP_BOARDS, "Boards"),
        (GROUP_SCHOOL, "Class 8-12"),
        (GROUP_COMPETITIVE, "Competitive"),
    ]

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    group = models.CharField(max_length=20, choices=GROUP_CHOICES)
    blurb = models.TextField(blank=True, default="")
    icon = models.CharField(max_length=120, blank=True, default="")
    display_order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["display_order", "name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)[:130] or "category"
            slug, n = base, 2
            while CourseCategory.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{n}"
                n += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Course(models.Model):

    # Which engine delivers this course. ACADEMIC = the cohort engine
    # (batches, teaching assignments); COACHING (JEE/NEET/...) reuses the
    # same engine later with board/stream/class_level left NULL.
    KIND_ACADEMIC = "ACADEMIC"
    KIND_COACHING = "COACHING"
    KIND_CHOICES = [
        (KIND_ACADEMIC, "Academy"),
        (KIND_COACHING, "Coaching"),
    ]

    # Lifecycle gate for the buy flow: only PUBLISHED courses (with an open
    # batch) appear in the student catalog. ARCHIVED hides from purchase but
    # keeps existing enrollments working.
    STATUS_DRAFT = "DRAFT"
    STATUS_PUBLISHED = "PUBLISHED"
    STATUS_ARCHIVED = "ARCHIVED"
    STATUS_COMING_SOON = "COMING_SOON"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_PUBLISHED, "Published"),
        (STATUS_ARCHIVED, "Archived"),
        (STATUS_COMING_SOON, "Coming Soon"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)

    kind = models.CharField(
        max_length=20, choices=KIND_CHOICES, default=KIND_ACADEMIC,
        db_index=True,
    )
    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_DRAFT,
        db_index=True,
    )
    # Explicit class level (6..12) instead of encoding it in the title.
    # NULL for coaching courses and legacy rows the backfill couldn't parse.
    class_level = models.PositiveSmallIntegerField(
        null=True, blank=True, db_index=True,
    )

    price = models.PositiveIntegerField(default=0, help_text="Price in paise (₹1 = 100 paise)")

    subscription_duration_days = models.PositiveIntegerField(
        default=30,
        help_text="How many days of access a single approved enrollment grants (default = 1 month)",
    )

    thumbnail = ProcessedImageField(
        upload_to="courses/thumbnails/",
        processors=[ResizeToFill(1200, 675)],
        format="WEBP",
        options={"quality": 80},
        blank=True,
        null=True,
        help_text="Cover image shown on course cards and the course detail hero (16:9).",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    board = models.ForeignKey(
        "Board",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="courses"
    )
    stream = models.ForeignKey(
        "Stream",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="courses"
    )

    slug = models.SlugField(max_length=220, unique=True, blank=True)
    mrp = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Original/list price in paise (₹1 = 100 paise); shown struck-through against price.",
    )
    discount_label = models.CharField(max_length=60, blank=True, default="")
    badge = models.CharField(max_length=60, blank=True, default="")
    is_featured = models.BooleanField(default=False)
    display_order = models.IntegerField(default=0)
    seo_title = models.CharField(max_length=200, blank=True, default="")
    seo_description = models.TextField(blank=True, default="")
    promo_video_url = models.URLField(blank=True, default="")
    categories = models.ManyToManyField(
        CourseCategory, blank=True, related_name="courses",
    )

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title)[:180] or "course"
            slug, n = base, 2
            while Course.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{n}"
                n += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return f"/courses/{self.slug}"

    def __str__(self):
        base = self.title

        if self.stream:
            base += f" - {self.stream.name}"

        if self.board:
            base += f" [{self.board.name}]"

        return base

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["title", "stream", "board"],
                name="unique_course_per_stream_board"
            )
        ]


class Subject(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name="subjects",
    )

    name = models.CharField(max_length=100)
    image = ProcessedImageField(
        upload_to="subjects/images/",
        processors=[ResizeToFill(800, 400)],
        format="WEBP",          # smaller than JPG/PNG
        options={"quality": 80},
        blank=True,
        null=True
    )
    textbook = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Textbook reference shown under the subject, e.g. 'Our Pasts III'.",
    )
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order"]
        constraints = [
            models.UniqueConstraint(
                fields=["course", "name"],
                name="unique_subject_per_course"
            )
        ]

    def __str__(self):
        return f"{self.course} → {self.name}"


class Chapter(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="chapters",
    )

    title = models.CharField(max_length=255)
    order = models.PositiveIntegerField(default=0)

    content_html = models.TextField(
        blank=True, default="",
        help_text="Chapter notes/content as HTML. Sanitized on save unless "
                  "'trusted html' is ticked.",
    )
    trusted_html = models.BooleanField(
        default=False,
        help_text="Skip HTML sanitization — only for first-party content.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    # --- Teacher-driven coverage (one shared state per course) ---
    # A teacher ticks this once the chapter has been taught. Every enrolled
    # student sees the same value, including students who join later.
    is_covered = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Marked by a teacher once this chapter has been taught.",
    )
    covered_at = models.DateTimeField(null=True, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="marked_chapters",
    )

    # --- Provenance: curated syllabus vs teacher-typed ---
    # A teacher can type a chapter name that isn't in the curated syllabus
    # (courses.services.resolve_or_create_chapter mints a real Chapter row for
    # it). Before this field there was no way to tell those apart from a
    # chapter an admin authored, which is what an admin needs in order to
    # review them and decide whether to promote one into the syllabus proper.
    #
    # Note on the backfill: rows that predate this field are indistinguishable
    # — the shipped resolve_or_create_chapter() path left no trace — so they
    # all default to is_custom=False. See migration 0036's docstring.
    # ── Term plan ────────────────────────────────────────────────────────
    # When this chapter is MEANT to be covered. Null = not planned, which is
    # the default and must stay meaningful: a subject with no planned dates
    # has no term plan, and the student UI then shows progress WITHOUT an
    # on-track judgement rather than inventing one.
    #
    # Note: Deliberately a date per CHAPTER rather than a start/end per subject
    # with chapters spread evenly. Syllabuses are not uniformly paced — a
    # 40-page chapter and a 6-page one do not take the same fortnight — and an
    # evenly-spread estimate would produce confident "BEHIND" labels that are
    # an artefact of the arithmetic, not of the class.
    planned_date = models.DateField(
        null=True,
        blank=True,
        help_text=(
            "When this chapter should be covered, per the term plan. "
            "Leave blank if the subject has no plan — progress is then shown "
            "without an on-track/behind judgement."
        ),
    )

    is_custom = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Typed by a teacher rather than authored as part of the "
                  "curated syllabus.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_chapters",
        help_text="The teacher who typed this chapter, for is_custom rows.",
    )
    # Set when an admin accepts a custom chapter into the syllabus. Kept as a
    # timestamp rather than flipping is_custom back to False so the fact that
    # it originated with a teacher is not erased by the promotion.
    promoted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["order"]
        constraints = [
            models.UniqueConstraint(
                fields=["subject", "title"],
                name="unique_chapter_per_subject"
            )
        ]

    def save(self, *args, **kwargs):
        if not self.trusted_html:
            from content.sanitize import clean_html
            self.content_html = clean_html(self.content_html)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title


class CourseDetail(models.Model):
    course = models.OneToOneField(
        Course,
        on_delete=models.CASCADE,
        related_name="details"
    )

    level = models.CharField(max_length=50, blank=True, default="")
    duration_weeks = models.PositiveIntegerField(default=0)
    syllabus = models.TextField(blank=True)

    language = models.CharField(max_length=50, default="English")
    requirements = models.TextField(blank=True)

    highlights = models.TextField(
        blank=True, default="",
        help_text="One item per line — the 'What you'll learn' list.",
    )
    includes = models.TextField(
        blank=True, default="",
        help_text="One item per line — the 'This course includes' list.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Details of {self.course.title}"


class Board(models.Model):
    TYPE_STATE = "STATE"
    TYPE_CENTRAL = "CENTRAL"

    # A competitive exam (MPSC, UPSC, NEET, JEE, SSC, banking…) is not a
    # school board and fits neither "State" nor "National" — forcing one made
    # the catalog claim, on a public page, that UPSC is a national *board*.
    # It is otherwise the same shape: a syllabus authority a course hangs off,
    # with its own logo and its own courses.
    TYPE_COMPETITIVE = "COMPETITIVE"

    # TYPE_CENTRAL displays as "National" — CBSE/ICSE/NIOS are national-level
    # boards and that is what everyone calls them, while "Central" reads as
    # the Union government rather than the board's reach.
    #
    # Only the LABEL changed. The stored value is still "CENTRAL", and it must
    # stay that way: it is a wire value, not an internal detail. It is
    # lowercased into the public `?group=` query param and the router's
    # `selectedBoardGroup` state (see the nav-menu payload below and
    # content/admin_serializers.py), so it is baked into shared links,
    # homepage CMS `link_state` rows already saved in the database, and the
    # seed fixtures. Renaming it would silently break every one of those.
    TYPE_CHOICES = [
        (TYPE_STATE, "State"),
        (TYPE_CENTRAL, "National"),
        (TYPE_COMPETITIVE, "Competitive exam"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    name = models.CharField(max_length=100, unique=True, db_index=True)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    board_type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES
    )
    description = models.CharField(max_length=255, blank=True, default="")
    logo = ProcessedImageField(
        upload_to="boards/logos/",
        processors=[ResizeToFill(1200, 675)],
        format="WEBP",
        options={"quality": 80},
        blank=True,
        null=True,
        help_text="Board logo shown on board cards / filters.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive boards render as 'Coming Soon' / dormant on the public site.",
    )
    display_order = models.IntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["board_type", "name"]
        indexes = [
            models.Index(fields=["name"]),
        ]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)[:130] or "board"
            slug, n = base, 2
            while Board.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{n}"
                n += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.board_type})"


class Stream(models.Model):
    STREAM_CHOICES = [
        ("SCIENCE", "Science"),
        ("COMMERCE", "Commerce"),
        ("ARTS", "Arts"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=20, choices=STREAM_CHOICES, unique=True)

    def __str__(self):
        return self.name


# ---------------------------------------------------------------------------
# NEW: Batch / cohort
#
# Promotes the old free-text Enrollment.batch_code into a real, queryable
# entity. A batch belongs to one course (e.g. "Batch 2026", "A13", "A15").
# Filtering, counting and capacity all become trivial and consistent.
# ---------------------------------------------------------------------------
class Batch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name="batches",
    )

    # Human-readable label shown in dashboards: "Batch 2026", "Morning A13"
    name = models.CharField(max_length=100)

    # Short operational code, unique within a course: "A13", "A15", "2026"
    code = models.CharField(max_length=20)

    # Academic session year, e.g. 2025 / 2026. Optional but handy for filtering.
    year = models.PositiveIntegerField(null=True, blank=True)

    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)

    capacity = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Max active students; leave blank for unlimited.",
    )

    price_override = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Paise; overrides Course.price for this batch. Leave blank to use the course price.",
    )

    is_active = models.BooleanField(
        default=True,
        help_text="Inactive batches are hidden from new enrollments.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-year", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["course", "code"],
                name="unique_batch_code_per_course",
            ),
        ]
        indexes = [
            models.Index(fields=["course", "is_active"]),
            models.Index(fields=["year"]),
        ]

    def __str__(self):
        return f"{self.course.title} — {self.name} ({self.code})"

    @property
    def seats_taken(self):
        # "ACTIVE" mirrors Enrollment.STATUS_ACTIVE (kept as a literal to avoid
        # a cross-app import at module load time).
        return self.enrollments.filter(status="ACTIVE").count()

    @property
    def is_full(self):
        return self.capacity is not None and self.seats_taken >= self.capacity

    @property
    def effective_price(self):
        return self.course.price if self.price_override is None else self.price_override


# Delivery-plane teaching roster: who teaches which subject, optionally
# scoped to a batch. batch=NULL means "course-wide" — the same convention
# every other content model here uses (LiveSession, Quiz, Assignment,
# StudyMaterial, SessionRecording all treat NULL batch as course-wide).
# This is the sole source of truth; SubjectTeacher (which was course-wide
# only and had no batch concept) has been retired and its rows migrated in
# as batch=NULL TeachingAssignments (courses/migrations — see the
# "migrate_subject_teacher_to_teaching_assignment" migration).
class TeachingAssignment(models.Model):
    ROLE_PRIMARY = "PRIMARY"
    ROLE_ASSISTANT = "ASSISTANT"
    ROLE_SUBSTITUTE = "SUBSTITUTE"
    ROLE_CHOICES = [
        (ROLE_PRIMARY, "Primary teacher"),
        (ROLE_ASSISTANT, "Assistant"),
        (ROLE_SUBSTITUTE, "Substitute"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    batch = models.ForeignKey(
        Batch,
        on_delete=models.CASCADE,
        related_name="teaching_assignments",
        null=True,
        blank=True,
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="teaching_assignments",
    )
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="teaching_assignments",
    )

    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_PRIMARY)
    order = models.PositiveIntegerField(default=1)

    # Audit trail instead of hard deletes: when a teacher leaves or is
    # substituted, END the row (is_active=False, ended_at=now) and add a new
    # one. "Who taught batch A13 maths in July" stays answerable.
    is_active = models.BooleanField(default=True, db_index=True)
    assigned_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="teaching_assignments_made",
    )

    class Meta:
        ordering = ["order"]
        constraints = [
            # A teacher appears once per (batch, subject) among ACTIVE rows.
            # NOTE: this only bites when batch IS NOT NULL — Postgres treats
            # each NULL as distinct even under a matching partial index, so
            # it is silently a no-op for course-wide (batch=NULL) rows. The
            # two constraints below cover that case explicitly.
            models.UniqueConstraint(
                fields=["batch", "subject", "teacher"],
                condition=models.Q(is_active=True),
                name="uniq_active_teacher_per_batch_subject",
            ),
            # Exactly one active PRIMARY per (batch, subject) — batch-scoped.
            models.UniqueConstraint(
                fields=["batch", "subject"],
                condition=models.Q(is_active=True, role="PRIMARY"),
                name="uniq_active_primary_per_batch_subject",
            ),
            # Course-wide case (batch IS NULL): a teacher appears once per
            # subject among active course-wide rows.
            models.UniqueConstraint(
                fields=["subject", "teacher"],
                condition=models.Q(is_active=True, batch__isnull=True),
                name="uniq_active_teacher_per_subject_courselevel",
            ),
            # Course-wide case: exactly one active PRIMARY per subject.
            models.UniqueConstraint(
                fields=["subject"],
                condition=models.Q(is_active=True, role="PRIMARY", batch__isnull=True),
                name="uniq_active_primary_per_subject_courselevel",
            ),
        ]
        indexes = [
            models.Index(fields=["teacher", "is_active"]),
            models.Index(fields=["batch", "subject", "is_active"]),
        ]

    def clean(self):
        # Guard the triangle: a batch-scoped row's subject must belong to
        # that batch's course. Course-wide (batch=NULL) rows have nothing to
        # check against.
        if self.batch_id and self.subject.course_id != self.batch.course_id:
            from django.core.exceptions import ValidationError
            raise ValidationError("Subject and batch belong to different courses.")

    def __str__(self):
        teacher_label = self.teacher.email if self.teacher_id else "(deleted teacher)"
        batch_label = self.batch.code if self.batch_id else "(course-wide)"
        return f"{batch_label} · {self.subject.name} → {teacher_label} ({self.role})"


class BoardNotifyRequest(models.Model):
    """A "notify me when {board} launches" lead, captured anonymously from a
    locked board chip on the public catalog. Visible only via Django admin —
    no dedicated review UI was requested."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    board = models.ForeignKey(Board, on_delete=models.CASCADE, related_name="notify_requests")
    email = models.EmailField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["board", "email"], name="unique_notify_per_board_email"),
        ]

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.email} → {self.board.name}"


class CourseNotifyRequest(models.Model):
    """A "notify me when {course} launches" lead, captured anonymously from a
    coming-soon course's "Notify me" button on the public catalog. Same shape
    and convention as BoardNotifyRequest above — visible only via Django
    admin, no dedicated review UI requested."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="notify_requests")
    email = models.EmailField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["course", "email"], name="unique_notify_per_course_email"),
        ]

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.email} → {self.course.title}"


class NavMenuLink(models.Model):
    """One curated row in the navbar's Courses mega-menu.

    The menu is normally DERIVED from the catalogue — board tabs and their
    classes for "school", competitive-tagged courses for "competitive" — and
    that is why it has always tracked reality without anyone editing it.

    This exists because derivation cannot express intent: it cannot hide a
    course you would rather not feature, cannot reorder, and cannot say
    anything at all about "Skill & Career", which had no catalogue backing
    and was therefore hardcoded in Navbar.jsx.

    Note: Replace, per column — decided 2026-09-10. A column with NO active rows
    behaves exactly as it does today. Add one row and you own that column
    outright. The alternative (appending to the derived list) was rejected
    because it gives no way to remove or reorder a derived entry, which is
    most of the reason to want this at all.

    A row points at either a real `course` or a free `href`. Preferring the
    FK matters: a renamed course keeps its link, and an unpublished one can
    be reported instead of silently becoming a dead menu entry — the exact
    failure this codebase keeps meeting.
    """

    GROUP_SCHOOL = "school"
    GROUP_COMPETITIVE = "competitive"
    GROUP_SKILL = "skill"
    GROUP_CHOICES = [
        (GROUP_SCHOOL, "School Education"),
        (GROUP_COMPETITIVE, "Competitive Exams"),
        (GROUP_SKILL, "Skill & Career"),
    ]

    group = models.CharField(max_length=16, choices=GROUP_CHOICES, db_index=True)
    # The sub-heading within the column: a board tab under "school", a
    # section heading under the other two. One field covers all three because
    # they are the same shape once rendered.
    heading = models.CharField(
        max_length=60, blank=True, default="",
        help_text="Groups links under a sub-heading. Leave blank for a flat list.",
    )
    label = models.CharField(max_length=60)
    course = models.ForeignKey(
        "courses.Course", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="nav_menu_links",
        help_text="Link to a real course — survives a rename.",
    )
    href = models.CharField(
        max_length=300, blank=True, default="",
        help_text="Used when no course is picked, e.g. /skill/browse",
    )
    soon = models.BooleanField(
        default=False, help_text="Show as an inert “Coming Soon” row.",
    )
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["group", "order", "id"]
        verbose_name = "Navbar menu link"

    def __str__(self):
        return f"{self.get_group_display()} · {self.label}"

    @property
    def resolved_href(self):
        """Where this row actually points, or None for a 'soon' row."""
        if self.soon:
            return None
        if self.course_id and self.course:
            return f"/courses/{self.course.slug}"
        return self.href or None

    def clean(self):
        super().clean()
        if self.course_id and self.href:
            raise ValidationError({
                "href": "Pick a course or type a link, not both — otherwise "
                        "which one wins is invisible from the menu.",
            })
        if not self.soon and not self.course_id and not self.href:
            raise ValidationError({
                "href": "A link needs somewhere to go. Pick a course, type a "
                        "link, or mark it “Coming Soon”.",
            })
