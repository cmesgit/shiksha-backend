# PLACEMENT: backend/content/models.py
#
# Editorial content models for ShikshaCom. Design goals:
#   • Draft → scheduled → published workflow on everything public-facing
#     (a single `status` + `publish_at` pair; `.published()` is the only
#     queryset the public API ever sees).
#   • Path-style blog slugs (`class-9/economics/chapter-1`) — identical to
#     the slugs the frontend already routes on, so every existing
#     /blogs/<slug> link keeps working when a post moves into the CMS.
#   • HTML bodies sanitized on save (defense-in-depth; see sanitize.py).
#     Fragments imported from the legacy extractor can be marked
#     `trusted_html=True` by staff to skip sanitization.
#   • Everything indexed the way the public API queries it.

import re
import uuid

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models

from .upload_paths import cms_upload_to
from .validators import validate_cms_image
from django.db.models import Q
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.text import slugify

from .blocks import blocks_to_text
from .sanitize import clean_html, clean_html_restricted

# ─────────────────────────────────────────────────────────────────
#  Shared bits
# ─────────────────────────────────────────────────────────────────

path_slug_validator = RegexValidator(
    regex=r"^[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)*$",
    message=(
        "Use lowercase letters, numbers and hyphens; separate path "
        "segments with single slashes (e.g. class-9/economics/chapter-1)."
    ),
)


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class PublishStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    # design_handoff_content_studio Phase 1. The review step the Content Studio
    # workflow needs, added to the EXISTING vocabulary rather than as a second
    # one. The handoff spec asked for draft/review/live/hidden on a separate set
    # of models; that would have meant two status vocabularies in one app where
    # "published" and "live" mean the same thing and "archived" and "hidden"
    # mean the same thing — the same three-names-for-one-concept trap already
    # recorded for COACHING/competitive/Competitive. One vocabulary, four values.
    REVIEW = "review", "In review"
    PUBLISHED = "published", "Published"
    ARCHIVED = "archived", "Archived"


class PublishableQuerySet(models.QuerySet):
    def published(self):
        """Everything the anonymous public may see, in one place."""
        return self.filter(
            status=PublishStatus.PUBLISHED,
            publish_at__lte=timezone.now(),
        )


class PublishableModel(TimeStampedModel):
    """Status + scheduled publish time. `publish_at` in the future makes a
    'published' row invisible until the clock passes it — that is the whole
    scheduling mechanism, no cron needed."""

    status = models.CharField(
        max_length=12,
        choices=PublishStatus.choices,
        default=PublishStatus.DRAFT,
        db_index=True,
    )
    publish_at = models.DateTimeField(
        default=timezone.now,
        db_index=True,
        help_text="Set in the future to schedule publication.",
    )

    objects = PublishableQuerySet.as_manager()

    class Meta:
        abstract = True

    @property
    def is_live(self):
        return (
            self.status == PublishStatus.PUBLISHED
            and self.publish_at <= timezone.now()
        )


class StatusedContentModel(TimeStampedModel):
    """Draft/review state for the CMS rows that used to have only ``is_active``.

    design_handoff_content_studio Phases 1 and 9. ``is_active`` conflated "not
    finished yet" with "deliberately taken down", and the difference between
    those two is the entire review workflow. ``status`` splits them.

    The boolean is gone as of ``content/0024``. Between Phase 1 and Phase 9 it
    lived on as a real column kept in step by ``save()`` — deliberately a
    column and never a property, because ``content/admin.py`` used it in
    ``list_filter`` and ``list_editable``, and a property there raises
    ``admin.E116``/``admin.E121`` and stops the process booting. Everything now
    reads and writes ``status`` directly, so the compatibility layer went with
    the column.

    Subclasses keep their own ``objects`` manager — this base deliberately does
    NOT set one, because ``Announcement`` relies on ``AnnouncementQuerySet``.
    """

    status = models.CharField(
        max_length=12,
        choices=PublishStatus.choices,
        default=PublishStatus.PUBLISHED,
        db_index=True,
        help_text=(
            "Draft and In review are invisible to the public. Published is "
            "live. Archived is deliberately taken down."
        ),
    )

    class Meta:
        abstract = True

    @property
    def is_live(self):
        return self.status == PublishStatus.PUBLISHED


class ContentTag(models.Model):
    name = models.CharField(max_length=50, unique=True)
    slug = models.SlugField(max_length=60, unique=True, blank=True)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


# ─────────────────────────────────────────────────────────────────
#  Blog posts (study chapters + editorial articles)
# ─────────────────────────────────────────────────────────────────

class ClassLevel(models.TextChoices):
    CLASS_8 = "8", "Class 8"
    CLASS_9 = "9", "Class 9"
    CLASS_10 = "10", "Class 10"
    CLASS_11 = "11", "Class 11"
    CLASS_12 = "12", "Class 12"
    GENERAL = "general", "General / not class-specific"


class Subject(models.TextChoices):
    SCIENCE = "science", "Science"
    MATHEMATICS = "mathematics", "Mathematics"
    HISTORY = "history", "History"
    GEOGRAPHY = "geography", "Geography"
    ECONOMICS = "economics", "Economics"
    CIVICS = "civics", "Civics"
    POLITICAL_SCIENCE = "political-science", "Political Science"
    ENGLISH = "english", "English"
    GENERAL = "general", "General"


class Locale(models.TextChoices):
    EN = "en", "English"
    HI = "hi", "Hindi"


class BlogPost(PublishableModel):
    # A Hindi translation is a full second BlogPost row, not a shared field
    # on this one — publishing/scheduling/view-counts are genuinely
    # independent per locale in practice (a translator finishes days after
    # the English post ships, or an editor reworks the English text without
    # touching the live Hindi version). `translation_group` links "the same
    # post in different languages" without forcing a shared-identity/child-
    # translation-table rewrite of the entire publish/CRUD/cache pipeline
    # below — a Hindi post is just another BlogPost row with locale="hi".
    translation_group = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)
    locale = models.CharField(max_length=8, choices=Locale.choices, default=Locale.EN, db_index=True)

    title = models.CharField(max_length=300)
    slug = models.CharField(
        max_length=220,
        blank=True,
        validators=[path_slug_validator],
        help_text=(
            "Path-style, e.g. class-9/economics/chapter-1. "
            "Left blank → built from class / subject / chapter. "
            "Unique per locale, not globally — a Hindi translation "
            "conventionally reuses the same slug as its English sibling, "
            "disambiguated by the public URL's /hi/ prefix rather than by "
            "the slug string itself."
        ),
    )
    class_level = models.CharField(
        max_length=10, choices=ClassLevel.choices,
        default=ClassLevel.GENERAL, db_index=True,
    )
    subject = models.CharField(
        max_length=24, choices=Subject.choices,
        default=Subject.GENERAL, db_index=True,
    )
    chapter_number = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="For chapter-wise study posts; leave empty for articles.",
    )

    excerpt = models.TextField(
        blank=True, default="",
        help_text="Short summary shown on listing cards (≈1–2 sentences).",
    )
    cover = models.ImageField(
        upload_to=cms_upload_to("content/blog", dated=True), blank=True, null=True,
        validators=[validate_cms_image],
        help_text="Card thumbnail. ~800×450 recommended.",
    )
    body_html = models.TextField(
        help_text="Chapter/article body as HTML. Sanitized on save unless "
                  "'trusted html' is ticked. When body_blocks is non-empty "
                  "this becomes a DERIVED FALLBACK — computed and stored on "
                  "every save for legacy consumers and non-block-aware code "
                  "paths, but the public reader treats body_blocks as "
                  "authoritative and renders from it directly at read time. "
                  "See shared/src/blogBlocks/render.js.",
    )
    body_blocks = models.JSONField(
        default=list, blank=True,
        help_text="Block-tree body (shared/src/blogBlocks/schema.js). When "
                  "non-empty, this is what the public reader actually "
                  "renders — never body_html. Validated on write against "
                  "content.blocks.KNOWN_BLOCK_TYPES; permissive on read, so "
                  "a block type added by a newer frontend build simply "
                  "contributes no text to reading_minutes on an older one.",
    )
    body_theme = models.JSONField(
        default=dict, blank=True,
        help_text="Palette override for a block-authored post — a subset "
                  "of the 24 tokens in schema.js's THEME_TOKENS, each a hex "
                  "color. Travels as plain JSON and is injected into the "
                  "reader iframe as a <style> block by the frontend; never "
                  "passed through clean_html(), since the sanitizer's "
                  "ALLOWED_TAGS has no 'style' tag and would strip it.",
    )
    body_html_source = models.TextField(
        blank=True, default="", editable=False,
        help_text="Body as submitted, before sanitization. Kept so a "
                  "future sanitizer rule change can't destroy authored "
                  "content the way it silently did before this field existed.",
    )
    trusted_html = models.BooleanField(
        default=False,
        help_text="Skip HTML sanitization — only for first-party fragments "
                  "imported from the legacy extractor.",
    )

    tags = models.ManyToManyField(ContentTag, blank=True, related_name="blog_posts")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="content_blog_posts",
    )
    is_featured = models.BooleanField(default=False, db_index=True)

    # SEO / derived
    seo_title = models.CharField(max_length=70, blank=True, default="")
    seo_description = models.CharField(max_length=170, blank=True, default="")
    reading_minutes = models.PositiveSmallIntegerField(default=1, editable=False)
    view_count = models.PositiveIntegerField(default=0, editable=False)

    class Meta:
        ordering = ["-publish_at"]
        indexes = [
            models.Index(fields=["status", "publish_at"], name="content_blog_live_idx"),
            models.Index(fields=["class_level", "subject"], name="content_blog_taxo_idx"),
            models.Index(fields=["translation_group"], name="content_blog_transgroup_idx"),
            models.Index(fields=["locale", "status", "publish_at"], name="content_blog_locale_live_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["class_level", "subject", "chapter_number", "locale"],
                condition=Q(chapter_number__isnull=False),
                name="content_blog_unique_chapter_locale",
            ),
            models.UniqueConstraint(
                fields=["slug", "locale"],
                name="content_blog_unique_slug_locale",
            ),
        ]

    # ── behaviour ──
    def _default_slug(self):
        parts = []
        if self.class_level and self.class_level != ClassLevel.GENERAL:
            parts.append(f"class-{self.class_level}")
        if self.subject and self.subject != Subject.GENERAL:
            parts.append(self.subject)
        if self.chapter_number:
            parts.append(f"chapter-{self.chapter_number}")
        else:
            parts.append(slugify(self.title)[:80] or "post")
        return "/".join(parts)

    def clean(self):
        super().clean()
        if self.slug:
            self.slug = self.slug.strip().strip("/").lower()
            path_slug_validator(self.slug)
            # The public /blogs/hi/<slug> route reserves "hi" (and any future
            # locale code) as the first path segment — a slug that starts
            # with it would collide with that prefix. Near-zero chance of
            # ever firing given how slugs are generated, but cheap to guard
            # once rather than discover in production.
            first_segment = self.slug.split("/", 1)[0]
            if first_segment in Locale.values:
                raise ValidationError(
                    {"slug": f"Slug can't start with the reserved locale segment \"{first_segment}\"."}
                )

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._default_slug()
        self.body_html_source = self.body_html
        if not self.trusted_html:
            self.body_html = clean_html(self.body_html)
        # A block-authored post's word count comes from the blocks
        # themselves, not the derived body_html fallback — the two can
        # briefly disagree (e.g. a stylesheet-only change never touches
        # body_blocks) and blocks are the source of truth for a block post.
        if self.body_blocks:
            word_source = blocks_to_text(self.body_blocks)
        else:
            word_source = re.sub(r"<[^>]+>", " ", self.body_html)
        self.reading_minutes = max(1, round(len(word_source.split()) / 200))
        if not self.seo_title:
            self.seo_title = self.title[:70]
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        # Mirrors content/serializers.py's `_blog_path()` — English stays
        # unprefixed, every other locale gets a /blogs/<locale>/ segment.
        # Used by the sitemap (content/sitemaps.py), which would otherwise
        # point a Hindi row at the English route.
        if self.locale == Locale.EN:
            return f"/blogs/{self.slug}"
        return f"/blogs/{self.locale}/{self.slug}"

    def __str__(self):
        return self.title


# ─────────────────────────────────────────────────────────────────
#  Current affairs
# ─────────────────────────────────────────────────────────────────

class AffairCategory(models.TextChoices):
    NATIONAL = "national", "National"
    INTERNATIONAL = "international", "International"
    ECONOMY = "economy", "Economy"
    POLITY = "polity", "Polity & Governance"
    SCI_TECH = "science-tech", "Science & Technology"
    ENVIRONMENT = "environment", "Environment"
    SPORTS = "sports", "Sports"
    AWARDS = "awards", "Awards & Persons"
    MISC = "misc", "Miscellaneous"


class CurrentAffair(PublishableModel):
    title = models.CharField(max_length=300)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    affair_date = models.DateField(
        db_index=True, default=timezone.localdate,
        help_text="The date the event/news belongs to (drives grouping).",
    )
    category = models.CharField(
        max_length=20, choices=AffairCategory.choices,
        default=AffairCategory.NATIONAL, db_index=True,
    )
    summary = models.TextField(
        blank=True, default="",
        help_text="1–3 sentence summary shown in the list.",
    )
    body_html = models.TextField(blank=True, default="")
    source_name = models.CharField(max_length=120, blank=True, default="")
    source_url = models.URLField(blank=True, default="")
    tags = models.ManyToManyField(ContentTag, blank=True, related_name="current_affairs")

    class Meta:
        ordering = ["-affair_date", "-publish_at"]
        indexes = [
            models.Index(fields=["status", "publish_at"], name="content_ca_live_idx"),
            models.Index(fields=["affair_date", "category"], name="content_ca_date_idx"),
        ]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title)[:180] or "affair"
            slug, n = base, 2
            while CurrentAffair.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{n}"
                n += 1
            self.slug = slug
        self.body_html = clean_html(self.body_html)
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return f"/current-affairs#{self.slug}"

    def __str__(self):
        return f"{self.affair_date} · {self.title}"


# ─────────────────────────────────────────────────────────────────
#  FAQs (per page)
# ─────────────────────────────────────────────────────────────────

class FAQPage(models.TextChoices):
    HOME = "home", "Homepage"
    COURSES = "courses", "Courses"
    COUNSELLING = "counselling", "Counselling"
    SKILLS = "skills", "Skill Development"
    GENERAL = "general", "General / FAQ page"


class FAQItem(StatusedContentModel):
    page = models.CharField(
        max_length=20, choices=FAQPage.choices,
        default=FAQPage.GENERAL, db_index=True,
    )
    question = models.CharField(max_length=300)
    answer_html = models.TextField()
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["page", "order", "id"]
        verbose_name = "FAQ item"

    def save(self, *args, **kwargs):
        self.answer_html = clean_html(self.answer_html)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"[{self.get_page_display()}] {self.question}"


# ─────────────────────────────────────────────────────────────────
#  Announcements (top strip / banners)
# ─────────────────────────────────────────────────────────────────

class AnnouncementLevel(models.TextChoices):
    INFO = "info", "Info"
    SUCCESS = "success", "Success"
    WARNING = "warning", "Warning"


class TickerSlot(models.TextChoices):
    """Where a ticker item may appear (design_handoff_live_ticker §1).

    Deliberately NOT a reuse of `HomeSection`: six of these eight are not
    homepage sections at all. Kept next to `Announcement` rather than beside
    `HomeSection` because these are that model's fields.
    """

    NAVBAR = "navbar", "Navbar strip (site-wide)"
    HERO = "hero", "Homepage hero circle"
    HOME_BAND = "home_band", "Homepage band"
    COURSES = "courses", "Courses rail"
    DASHBOARD = "dashboard", "Student dashboard rail"
    FOOTER = "footer", "Footer strip"
    AUTH_LOGIN = "auth_login", "Auth · login"
    AUTH_SIGNUP = "auth_signup", "Auth · signup"


class TickerKind(models.TextChoices):
    """The eight card treatments the design actually draws.

    Note: This is NOT the eight content types from the design Q&A — those named a
    blog-post card the design never drew, and never named MILESTONE or
    MENTOR_SPOTLIGHT. Decided 2026-09-10 (handoff README §14 #11): follow what
    is drawn, so every value has a rendering. Adding `blog_post` later is one
    line plus a card design.
    """

    NEW_COURSE = "new_course", "New course"
    ENROLMENT = "enrolment", "Enrolment"
    NEW_MENTOR = "new_mentor", "New mentor"
    PRACTICE = "practice", "Practice set"
    DEADLINE = "deadline", "Deadline"
    MILESTONE = "milestone", "Milestone"
    CURRENT_AFFAIRS = "current_affairs", "Current affairs"
    # The odd one out: it aggregates ("Three new mentors") and carries its own
    # section headline, and only ever targets the two auth slots.
    MENTOR_SPOTLIGHT = "mentor_spotlight", "Mentor spotlight"


#: Kinds that render a glyph or an avatar instead of a big number.
KINDS_WITHOUT_METRIC = frozenset({
    TickerKind.NEW_COURSE, TickerKind.CURRENT_AFFAIRS, TickerKind.NEW_MENTOR,
})


class AnnouncementQuerySet(models.QuerySet):
    def live(self):
        now = timezone.now()
        # Reads `status`. The `is_active` boolean this used to filter on was
        # dropped in content/0024.
        return self.filter(
            status=PublishStatus.PUBLISHED, starts_at__lte=now,
        ).filter(
            Q(ends_at__isnull=True) | Q(ends_at__gte=now)
        )

    def for_slot(self, slot):
        """Live items targeting one `TickerSlot`, pinned ones first.

        Note: Matches the JSON as TEXT rather than using `slots__contains=[slot]`.
        That lookup is **PostgreSQL-only — it raises NotSupportedError on
        SQLite**, which is what `config.settings_test` runs on. A vendor branch
        would be worse than this: the Postgres arm would be the one serving
        production and the one no test ever executes. Measured both ways on
        both engines 2026-09-10.

        The needle is quoted (`"navbar"`, not `navbar`) so one slot name can
        never match inside another, and `contains` is case-sensitive against
        values `clean()` has already restricted to the enum. This table holds
        single-digit rows, so losing the index is not a cost worth a second
        code path.

        Note: **An empty `slots` counts as navbar.** Migration 0036 backfills the
        rows that existed, but the field defaults to `[]`, so anything created
        by a path that does not set it — the Django admin, a fixture, a
        management command, a test — would otherwise be written successfully
        and then be invisible on the strip, with no error anywhere. That is
        the same silent-emptying this feature is supposed to prevent, just
        moved from old rows to new ones. A plain announcement with no ticker
        targeting IS a strip announcement; the backfill and this fallback are
        deliberately belt and braces.
        """
        match = Q(_slots_text__contains=f'"{slot}"')
        if slot == TickerSlot.NAVBAR:
            match |= Q(slots=[])
        return self.live().annotate(
            _slots_text=Cast("slots", models.TextField())
        ).filter(match).order_by("-pinned", "order", "-starts_at")


class Announcement(StatusedContentModel):
    message = models.CharField(max_length=300)
    link_url = models.CharField(
        max_length=300, blank=True, default="",
        help_text="Optional. Internal path (/courses) or full URL.",
    )
    link_label = models.CharField(max_length=60, blank=True, default="")
    level = models.CharField(
        max_length=10, choices=AnnouncementLevel.choices,
        default=AnnouncementLevel.INFO,
    )
    starts_at = models.DateTimeField(default=timezone.now)
    ends_at = models.DateTimeField(
        null=True, blank=True, help_text="Leave empty to run indefinitely.",
    )
    order = models.PositiveSmallIntegerField(default=0)

    # ── Live ticker (design_handoff_live_ticker Phase 1) ──────────────────
    # This model was already ~70% of a ticker item and already rendered the
    # navbar strip, so the ticker extends it rather than adding a second
    # table. See the handoff README §0 — a parallel model has been proposed
    # and refused here three times before.
    slots = models.JSONField(
        default=list, blank=True,
        help_text="Which surfaces this may appear on. Empty behaves as navbar-only.",
    )
    # Blank is meaningful: a plain strip announcement has no card treatment.
    # `clean()` requires a kind only once a card slot is targeted, which is
    # what lets every pre-ticker row stay valid untouched.
    kind = models.CharField(
        max_length=24, choices=TickerKind.choices, blank=True, default="",
        help_text="Card treatment. Required for any slot other than the navbar strip.",
    )
    body = models.TextField(
        blank=True, default="",
        help_text="Optional second line on card slots. The navbar strip ignores it.",
    )
    # Deliberately separate from metric_label: that one is the UNIT paired
    # with metric_value (and is only ever shown when this kind carries a
    # number — KINDS_WITHOUT_METRIC and DEADLINE never see it). caption is a
    # short standalone line next to the kind badge, available on every kind
    # regardless of whether it has a number at all.
    caption = models.CharField(
        max_length=60, blank=True, default="",
        help_text="Optional short line next to the kind badge, e.g. "
                  "'Enrolling now'. Shown (or not) on every kind — unlike "
                  "the featured number below, it never depends on one.",
    )
    # Same dual field/URL pair as HomeListItem, resolved to one `img` by the
    # serializer. Registered in content/media.py so the Pictures screen counts
    # it and the 409 delete guard protects it.
    image = models.ImageField(
        upload_to=cms_upload_to("content/ticker"), blank=True, null=True,
        validators=[validate_cms_image],
    )
    image_url = models.URLField(
        blank=True, default="", help_text="Used if no image file is uploaded.",
    )
    pinned = models.BooleanField(
        default=False, help_text="Sorts ahead of everything else in its slots.",
    )
    metric_value = models.CharField(
        max_length=16, blank=True, default="",
        help_text="The big number on the card, e.g. 2,400. Text, not a number — "
                  "the design renders thousands separators. Leave empty for a "
                  "deadline; that one is derived from the end time.",
    )
    metric_label = models.CharField(
        max_length=24, blank=True, default="",
        help_text="Its unit, e.g. STUDENTS or QUESTIONS.",
    )

    objects = AnnouncementQuerySet.as_manager()

    class Meta:
        ordering = ["order", "-starts_at"]

    @property
    def resolved_metric(self):
        """``(value, label)`` for the card's big number, or ``None``.

        DEADLINE is **derived, never stored** (handoff README §14 #12): a
        stored "21 DAYS LEFT" is wrong tomorrow and nothing would ever correct
        it. Every other kind uses what the admin typed.
        """
        if self.kind == TickerKind.DEADLINE:
            if not self.ends_at:
                return None
            days = (self.ends_at - timezone.now()).days
            if days < 0:
                return None
            label = self.metric_label or ("DAY LEFT" if days == 1 else "DAYS LEFT")
            return (str(days), label)
        if self.metric_value:
            return (self.metric_value, self.metric_label)
        return None

    def save(self, *args, **kwargs):
        """Downscale a newly-uploaded ticker picture before it is stored.

        Guarded on `_committed`: a FieldFile that has already been saved is
        committed, so this only fires for a file arriving on THIS save. Without
        that check every unrelated edit — flipping `status` from the row's
        switch, say — would re-open and re-compress the same image, losing a
        little quality each time.
        """
        img = self.image
        if img and not getattr(img, "_committed", True):
            from .validators import downscale_for_ticker

            smaller = downscale_for_ticker(img)
            if smaller is not None:
                name = (img.name or "ticker").rsplit("/", 1)[-1].rsplit(".", 1)[0]
                # save=False: we are already inside save(), and letting the
                # FieldFile save itself here would recurse.
                self.image.save(f"{name}.webp", smaller, save=False)
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({"ends_at": "Must be after the start time."})

        if not isinstance(self.slots, list):
            raise ValidationError({"slots": "Must be a JSON list."})
        # Validated against the enum, and ALL of it — mirroring the rule on
        # ShowcaseCourse.categories. A slot whose surface is not built yet, or
        # is switched off, must still be saveable; rejecting it here would turn
        # "that surface is off" into "these items can no longer be edited".
        invalid = sorted(set(self.slots) - set(TickerSlot.values))
        if invalid:
            raise ValidationError({
                "slots": f"Unknown slot{'s' if len(invalid) > 1 else ''}: "
                         f"{', '.join(invalid)}. Valid: "
                         f"{', '.join(TickerSlot.values)}.",
            })

        card_slots = set(self.slots) - {TickerSlot.NAVBAR}
        if card_slots and not self.kind:
            raise ValidationError({
                "kind": "Required once this appears anywhere but the navbar "
                        f"strip (targets {', '.join(sorted(card_slots))}). The "
                        "strip renders a line of text; every other slot renders "
                        "a card, and the card's treatment comes from the kind.",
            })

        # Refuse rather than silently ignore. A stored deadline metric is
        # discarded by `resolved_metric`, so accepting it would mean an admin
        # types 21, sees it vanish from the card, and has nothing to debug.
        if self.kind == TickerKind.DEADLINE and self.metric_value:
            raise ValidationError({
                "metric_value": "Leave empty for a deadline — the days-left "
                                "number is counted from the end time on every "
                                "read, so a stored one would be wrong tomorrow.",
            })
        if self.kind in KINDS_WITHOUT_METRIC and self.metric_value:
            raise ValidationError({
                "metric_value": f"A '{TickerKind(self.kind).label}' card shows a "
                                "glyph or an avatar, not a number — this would "
                                "never be rendered.",
            })

    def __str__(self):
        return self.message


# ─────────────────────────────────────────────────────────────────
#  Homepage showcase cards ("Featured courses" grid)
# ─────────────────────────────────────────────────────────────────

class ShowcaseCategory(models.Model):
    """One filter tab above the homepage 'Featured courses' grid.

    This list used to be hardcoded in THREE places that had to be edited and
    deployed together — `ShowcaseCourse.CATEGORY_CHOICES` here,
    `COURSE_TABS` in shiksha-frontend's homeData.js, and a literal
    `CATEGORY_CHOICES` array in Admin-dashboard's CardFormModal.jsx — kept in
    sync by comment alone. Adding one tab was a three-repo coordinated deploy,
    so in practice nobody added one.

    `is_active`, not `status`: this is taxonomy, not published content. It has
    no draft/review/archive lifecycle and no revisions, and the sibling
    taxonomy model `courses.CourseCategory` uses `is_active` for the same
    reason. (The six *content* models moved off `is_active` onto `status` in
    migration content/0024 — that change was about content, not taxonomy.)
    """

    # Matches the slugs already stored in ShowcaseCourse.categories, so the
    # seed migration makes every existing card valid with no data migration on
    # the JSON column itself. SlugField accepts "class8-12".
    slug = models.SlugField(
        max_length=40, unique=True,
        help_text='Stored on cards, and the tab id the homepage filters by. '
                  'Cannot be "all" — see clean().',
    )
    label = models.CharField(
        max_length=40, help_text='Shown on the tab, e.g. "Class 8–12".',
    )
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(
        default=True,
        help_text="Uncheck to hide the tab without untagging any card.",
    )

    class Meta:
        ordering = ["order", "slug"]
        verbose_name = "showcase category"
        verbose_name_plural = "showcase categories"

    def clean(self):
        super().clean()
        # "all" is a reserved sentinel the homepage treats as "no filter
        # applied" and renders itself. A real category with that slug would
        # give the grid two "All" tabs, one of which filters for cards tagged
        # with the literal string "all" and so always renders empty.
        if (self.slug or "").strip().lower() == "all":
            raise ValidationError({
                "slug": '"all" is reserved — the homepage always shows an "All" '
                        "tab of its own. Choose a different slug.",
            })

    def __str__(self):
        return self.label


class ShowcaseCourse(StatusedContentModel):
    """One card in the homepage 'Featured courses' grid. Field names mirror
    the frontend's homeData.js entries so the section can render straight
    from this endpoint."""

    title = models.CharField(max_length=120)
    level_label = models.CharField(
        max_length=40, help_text='Chip on the thumbnail, e.g. "Foundation".',
    )
    ribbon = models.CharField(
        max_length=20, blank=True, default="",
        help_text='Optional corner ribbon, e.g. "Bestseller".',
    )
    # NOTE: `stars` / `review_count` used to live here. They were never derived
    # from anything — no review model references Course or ShowcaseCourse — so
    # they rendered hand-typed numbers as if they were real social proof.
    # Removed in migration 0017. Reintroduce only as an aggregate over a real
    # review table, never as an editable column.
    fact_line = models.CharField(
        max_length=80, default="1 Year · Online · Full access",
    )
    price_label = models.CharField(
        max_length=20, blank=True, default="",
        help_text='e.g. "1,500" (₹/month). Empty + tutor set = Coming Soon.',
    )
    tutor_name = models.CharField(max_length=80, blank=True, default="")

    # ── Overriding a linked course ────────────────────────────────────
    # A card linked to a Course or Board derives its title, price and picture
    # from that row on every read (courses/views.py's featured endpoint), which
    # is what keeps the homepage honest when a course is renamed. There was no
    # way out of that, so a card could never say anything the course didn't.
    #
    # Precedence deliberately is NOT flipped to "your value wins if set": every
    # linked card on prod already carries a stale `title` from before it was
    # linked (card 10 holds "CBSE (Central Board)" but renders the Board's
    # "CBSE"), and nine carry a stale `price_label` of "1,500". Flipping would
    # have silently rewritten the live homepage. So this is opt-in, per card,
    # and defaults to today's behaviour.
    use_own_details = models.BooleanField(
        default=False,
        help_text="Use this card's own title, price and picture instead of the "
                  "linked course's.",
    )
    # Tri-state on purpose: NULL follows the linked course's status, which is
    # what all 7 coming-soon cards do today. True/False force the badge on or
    # off for a card whose course status says otherwise.
    coming_soon_override = models.BooleanField(
        null=True, blank=True,
        help_text="Leave unset to follow the linked course. Set to force the "
                  "“Coming Soon” badge on or off.",
    )

    is_explore_card = models.BooleanField(
        default=False, help_text="Render a single 'Explore Programs' button.",
    )
    # The original hardcoded tab list. NO LONGER the validation source — that
    # is the ShowcaseCategory table (see clean()). Kept only to document where
    # the seed in migration content/0028 came from; that migration creates
    # those three rows so every card already on prod stays valid.
    # Do not add to this — add a ShowcaseCategory row instead.
    CATEGORY_CHOICES = ("boards", "class8-12", "competitive")

    categories = models.JSONField(
        default=list,
        blank=True,
        help_text='Filter tabs this card appears in, e.g. ["class8-12"].',
    )
    gradient_css = models.CharField(
        max_length=160,
        default="rgba(15,157,107,0.72),rgba(11,91,62,0.88)",
        help_text="Two rgba() stops for the thumbnail overlay.",
    )
    image = models.ImageField(
        upload_to=cms_upload_to("content/showcase"), blank=True, null=True,
        validators=[validate_cms_image],
    )
    image_url = models.URLField(
        blank=True, default="",
        help_text="Used if no image file is uploaded.",
    )
    icon = models.CharField(
        max_length=12, default="book",
        # Keys must match shiksha-frontend's FeaturedCourses.jsx CAT_ICON_PATHS,
        # which already has SVGs for all of these — this choices list previously
        # only exposed 3 of the 7+ icons the public frontend could already render.
        choices=[
            ("book", "Book"), ("flask", "Flask"), ("calc", "Calculator"),
            ("compass", "Compass"), ("pulse", "Pulse"), ("target", "Target"),
            ("bank", "Bank"), ("shield", "Shield"), ("medal", "Medal"),
            ("institution", "Institution"),
        ],
    )
    link_path = models.CharField(max_length=200, blank=True, default="/courses")
    link_state = models.JSONField(
        default=dict, blank=True,
        help_text='router state, e.g. {"selectedBoardGroup":"central",'
                  '"selectedBoard":"cbse"}',
    )
    course = models.ForeignKey(
        "courses.Course",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="showcase_cards",
        help_text="Optional link to a real course. When set, link_path/link_state "
                  "are derived server-side instead of the manual values.",
    )
    board = models.ForeignKey(
        "courses.Board",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="showcase_cards",
    )
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def clean(self):
        super().clean()
        if not isinstance(self.categories, list):
            raise ValidationError({"categories": "Must be a JSON list."})
        elif self.categories:
            # Validated against the live taxonomy rather than a constant, so a
            # new tab needs no deploy. Only hit when the card actually carries
            # tags, so an untagged card costs no query.
            #
            # Deliberately checks ALL categories, not just active ones: a tab
            # can be switched off to hide it from the homepage, and rejecting
            # its slug here would make every card still tagged with it
            # unsaveable — turning "hide this tab" into "corrupt these cards".
            valid = set(
                ShowcaseCategory.objects.values_list("slug", flat=True)
            )
            invalid = sorted(set(self.categories) - valid)
            if invalid:
                raise ValidationError({
                    "categories": f"Unknown categor{'y' if len(invalid) == 1 else 'ies'}: "
                                  f"{', '.join(invalid)}. Valid: "
                                  f"{', '.join(sorted(valid)) or '(none defined yet)'}.",
                })
        if self.course_id and self.is_explore_card:
            raise ValidationError({
                "is_explore_card": "A card linked to a real course can't also be a "
                                   "generic 'Explore Programs' card.",
            })

    def __str__(self):
        return self.title


# ─────────────────────────────────────────────────────────────────
#  Homepage content (Hero, WhyShiksha, TeachersStudents, BrowseCategories,
#  WhyChoose, Resources, Collaborate, Cta — everything on the public
#  homepage NOT already covered by ShowcaseCourse/FAQItem above)
# ─────────────────────────────────────────────────────────────────

class HomeSection(models.TextChoices):
    HERO = "hero", "Hero"
    WHY_SHIKSHA = "why_shiksha", "Why Shiksha"
    TEACHERS_STUDENTS = "teachers_students", "Teachers & Students"
    # design_handoff_homepage_v5 §3.4 / Phase 1: "Learn a skill from someone
    # who does it" — the Skill Dev promo band on the homepage. Copy is
    # static (homeData.js) through v5 Phase 1-5; this key only exists so the
    # section can take part in HomeSectionOrder's reorder/show-hide list like
    # every other section. Making it CMS-editable is optional future work.
    SKILL_DEV = "skill_dev", "Skill Dev"
    BROWSE_CATEGORIES = "browse_categories", "Browse Categories"
    # Rendered on the homepage (ShowcaseCourse-backed, see above) but has no
    # HomeContentBlock content of its own today — included here so it can
    # still take part in HomeSectionOrder's reorder/show-hide list below.
    FEATURED_COURSES = "featured_courses", "Featured Courses"
    WHY_CHOOSE = "why_choose", "Why Choose ShikshaCom"
    RESOURCES = "resources", "Resources & Support"
    COLLABORATE = "collaborate", "Collaborate"
    # Same as FEATURED_COURSES — FAQItem-backed, no HomeContentBlock of its
    # own, but still a real reorderable/hideable homepage section.
    FAQ = "faq", "FAQ"
    CTA = "cta", "Closing CTA"
    # /courses page (not the homepage) — reuses this same singleton-per-
    # section content-block table so its hero heading/copy/CTAs/illustration
    # are admin-editable through the identical HomeContentBlock pattern,
    # rather than inventing a second, courses-specific content model. Never
    # appears in HomeSectionOrder — that model is homepage-sequence only.
    COURSES_HERO = "courses_hero", "Courses Hero"
    # /about page — same reasoning as COURSES_HERO. Its five sections were
    # 100% hardcoded in About2.jsx (including a stray "dont hack us !!" left
    # in the hero badge), so nothing on that page could be corrected without
    # a frontend deploy. Prose lives in HomeContentBlock, the repeatable
    # bullets/pillars/cards in HomeListItem. Not homepage sections, so they
    # stay out of HOMEPAGE_SECTIONS and HomeSectionOrder.
    ABOUT_HERO = "about_hero", "About — Hero"
    ABOUT_VISION = "about_vision", "About — Our Vision"
    ABOUT_MISSION = "about_mission", "About — Our Mission"
    ABOUT_VALUES = "about_values", "About — Our Values"
    ABOUT_WHY = "about_why", "About — Why Choose ShikshaCom"
    # The closing "Ready to learn with ShikshaCom?" band, added with the /about
    # redesign. It has no repeatable rows — heading, one line of copy and two
    # buttons — so it stays out of SECTIONS_WITH_LIST_ITEMS and uses the
    # cta_primary_*/cta_secondary_* columns the hero already uses. Without this
    # the band was the one part of the redesigned page an editor could not
    # touch, including the two links it sends every visitor to.
    ABOUT_CTA = "about_cta", "About — Closing CTA"
    # The /contact page, same story as the About sections above: its
    # heading, blurb and all four detail cards were hardcoded in
    # Contact.jsx, so correcting a phone number meant a code change and a
    # frontend deploy. One block for the header; the cards are list items
    # on this section, so an office or number can be added or removed
    # rather than being fixed at four.
    CONTACT_HERO = "contact_hero", "Contact — Header & details"
    # design_handoff_live_ticker Phase 4: a band of ticker cards between the
    # homepage sections. A real homepage section so an admin positions it with
    # the same drag-reorder as everything else — the alternative was a
    # hardcoded index, which is precisely the thing HomeSectionOrder exists to
    # avoid. Its CONTENT comes from the ticker queue, not from HomeListItem,
    # so it is in LIST_CONTENT_ELSEWHERE below rather than
    # SECTIONS_WITH_LIST_ITEMS.
    TICKER_BAND = "ticker_band", "Homepage ticker band"
    # The Android-app promo band (QR code + direct APK link — there is no
    # Play Store listing yet, see shikshacom_app/store_assets/). Block-only,
    # same shape as CTA/HERO (no HomeListItem rows), so it is not in
    # SECTIONS_WITH_LIST_ITEMS below.
    DOWNLOAD_APP = "download_app", "Get the app"


HOMEPAGE_SECTIONS = [
    HomeSection.HERO, HomeSection.TEACHERS_STUDENTS, HomeSection.SKILL_DEV,
    HomeSection.COLLABORATE,
    HomeSection.FEATURED_COURSES, HomeSection.BROWSE_CATEGORIES,
    HomeSection.RESOURCES, HomeSection.WHY_CHOOSE, HomeSection.WHY_SHIKSHA,
    HomeSection.FAQ, HomeSection.CTA, HomeSection.TICKER_BAND,
    HomeSection.DOWNLOAD_APP,
]  # excludes COURSES_HERO — matches ShikshaHome.jsx's DEFAULT_ORDER, with one
   # deliberate exception: SKILL_DEV sits here where design_handoff_homepage_v5
   # places it (right after TEACHERS_STUDENTS) ahead of DEFAULT_ORDER actually
   # moving it there in v5 Phase 5 — a fresh DB seeded between Phase 1 and
   # Phase 5 gets the final position up front instead of needing a reorder.
   # HomeSectionOrder's seed migration uses this list, so this order is what a
   # FRESH database gets. It does NOT touch a database that has already been
   # seeded (0008 has run there) — use `manage.py reorder_homepage_sections`
   # for those, which is the only thing that changes a live site.


# Sections whose public component actually RENDERS HomeListItem rows.
#
# Verified one by one against shiksha-frontend: each of these destructures
# `items` from useHomeContent(section). The five that do not — HERO,
# FEATURED_COURSES, FAQ, CTA, COURSES_HERO — take only `block`, so a list item
# saved against them is invisible on the live site forever. Both CMS editors
# used to offer the list panel on every section regardless, so editors filled
# it in, saw it save, and nothing ever appeared.
#
# If a frontend section starts rendering `items`, add it here — this set is
# what the editors gate the panel on.
SECTIONS_WITH_LIST_ITEMS = frozenset({
    HomeSection.WHY_SHIKSHA,        # WhyShiksha.jsx
    HomeSection.TEACHERS_STUDENTS,  # TeachersStudents.jsx
    HomeSection.BROWSE_CATEGORIES,  # BrowseCategories.jsx
    HomeSection.WHY_CHOOSE,         # WhyChooseShiksha.jsx
    HomeSection.RESOURCES,          # Resources.jsx
    HomeSection.COLLABORATE,        # Collaborate.jsx
    HomeSection.CONTACT_HERO,       # Contact.jsx — the detail cards
    HomeSection.ABOUT_HERO,         # About2.jsx — stickers
    HomeSection.ABOUT_VISION,       # About2.jsx — bullets
    HomeSection.ABOUT_MISSION,      # About2.jsx — pillars
    HomeSection.ABOUT_VALUES,       # About2.jsx — core + digital
    HomeSection.ABOUT_WHY,          # About2.jsx — numbered
})


# The one section whose content block also carries a cap on how many showcase
# cards the homepage grid renders, stored as `extra.max_cards` and read by
# shiksha-frontend's FeaturedCourses.jsx. Blank means 6; 0 means show every
# published card. Named here rather than in the editors so both agree.
SECTION_WITH_CARD_CAP = HomeSection.FEATURED_COURSES


# Two of those five DO have repeatable content on the page — it just lives in
# another model, edited on another screen. Saying so beats silently hiding the
# panel and leaving the editor to wonder where the cards come from.
LIST_CONTENT_ELSEWHERE = {
    HomeSection.FEATURED_COURSES: {
        "label": "Course cards",
        "url": "/content/cards",
        "note": "The cards in this section come from your courses, not from a "
                "list here. Add or reorder them on the Course cards screen.",
    },
    HomeSection.FAQ: {
        "label": "Answers",
        "url": "/content/questions",
        "note": "The questions in this section come from your answers, not "
                "from a list here. Edit them on the Questions & notices screen.",
    },
    HomeSection.TICKER_BAND: {
        "label": "Ticker items",
        "url": "/content/ticker",
        "note": "The cards in this band come from the live ticker queue, not "
                "from a list here. Add one on the Live ticker screen and tick "
                "“Homepage band”.",
    },
}


from .presentation import validate_home_display_settings

class HomeContentBlock(StatusedContentModel):
    """One row per homepage section — its heading/copy/CTA/hero image.
    `section` is unique: this is a singleton-per-section table, not a list."""

    section = models.CharField(
        max_length=24, choices=HomeSection.choices, unique=True, db_index=True,
    )
    eyebrow = models.CharField(max_length=80, blank=True, default="")
    heading = models.CharField(max_length=200, blank=True, default="")
    heading_secondary = models.CharField(
        max_length=200, blank=True, default="",
        help_text=(
            "Optional 2nd half of a two-part heading, rendered in the accent "
            "colour. Used by hero, featured_courses, faq, courses_hero, "
            "contact_hero and the five about_* sections."
        ),
    )
    subhead = models.CharField(max_length=300, blank=True, default="")
    body = models.TextField(blank=True, default="")
    cta_primary_label = models.CharField(max_length=60, blank=True, default="")
    cta_primary_href = models.CharField(max_length=200, blank=True, default="")
    cta_secondary_label = models.CharField(max_length=60, blank=True, default="")
    cta_secondary_href = models.CharField(max_length=200, blank=True, default="")
    image = models.ImageField(
        upload_to=cms_upload_to("content/home"), blank=True, null=True,
        validators=[validate_cms_image],
    )
    image_url = models.URLField(
        blank=True, default="", help_text="Used if no image file is uploaded.",
    )
    extra = models.JSONField(
        default=dict, blank=True,
        help_text="Rare escape valve for a section-specific single value that "
                  "doesn't warrant its own column. Should normally be empty.",
    )

    display_settings = models.JSONField(
        default=dict, blank=True, validators=[validate_home_display_settings],
        help_text="Default, custom or hidden for individual content fields and collections.",
    )

    class Meta:
        ordering = ["section"]
        verbose_name = "Homepage content block"

    def save(self, *args, **kwargs):
        self.body = clean_html_restricted(self.body)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"[{self.get_section_display()}] content block"


class HomeSectionOrder(TimeStampedModel):
    """One row per homepage section, controlling render sequence + whether
    it shows at all — independent of HomeContentBlock, which is about a
    section's copy/CTA. A section can be reordered or hidden even before any
    content block exists for it (e.g. FEATURED_COURSES/FAQ, which have no
    HomeContentBlock row at all)."""

    section = models.CharField(
        max_length=24, choices=HomeSection.choices, unique=True, db_index=True,
    )
    order = models.PositiveSmallIntegerField(default=0, db_index=True)
    is_visible = models.BooleanField(default=True)

    class Meta:
        ordering = ["order"]
        verbose_name = "Homepage section order"

    def __str__(self):
        return f"#{self.order} {self.get_section_display()}"


class HomeListVariant(models.TextChoices):
    DEFAULT = "default", "Default"
    MARQUEE_CHIP = "marquee_chip", "Marquee chip (Collaborate)"
    STAT_CHIP = "stat_chip", "Stat chip (Collaborate)"
    # /about page shapes. A section can hold more than one list (Values has
    # both "Our Core Values" and "Digital Mode of Learning"), so the variant
    # is what separates them rather than inventing extra sections.
    BULLET = "bullet", "Bullet (About — secondary list)"
    PILLAR = "pillar", "Pillar (About — Mission icon row)"
    NUMBERED = "numbered", "Numbered card (About — Why Choose)"
    # The About hero's row of small illustrations. Unlike every variant above
    # it carries no copy at all — the image *is* the content — so a row of
    # these is expected to have empty title/body.
    STICKER = "sticker", "Sticker (About — hero image row)"
    CONTACT_CARD = "contact_card", "Contact card (Contact — details)"


class HomeListItem(StatusedContentModel):
    """A repeatable card/chip within a homepage section (e.g. WhyShiksha's
    feature cards, BrowseCategories' category cards, Collaborate's marquee
    chips and stat chips — distinguished by `variant`)."""

    section = models.CharField(
        max_length=24, choices=HomeSection.choices, db_index=True,
    )
    variant = models.CharField(
        max_length=20, choices=HomeListVariant.choices, default=HomeListVariant.DEFAULT,
    )
    icon = models.CharField(
        max_length=40, blank=True, default="",
        help_text="Icon key from the frontend's shared icon set.",
    )
    title = models.CharField(max_length=120, blank=True, default="")
    subtitle = models.CharField(max_length=160, blank=True, default="")
    body = models.TextField(blank=True, default="")
    pills = models.JSONField(
        default=list, blank=True,
        help_text="Short tag list, e.g. BrowseCategories' subject pills.",
    )
    stat_text = models.CharField(max_length=160, blank=True, default="")
    cta_label = models.CharField(max_length=60, blank=True, default="")
    cta_href = models.CharField(max_length=200, blank=True, default="")
    tint = models.CharField(
        max_length=20, blank=True, default="",
        help_text="Design-token key (e.g. violet/green/gold) — the frontend "
                  "maps this to a CSS variable, never a raw color.",
    )
    # Same dual field/URL pair as HomeContentBlock, resolved to a single `img`
    # by the serializer. Added so per-card artwork (the About hero's sticker
    # row, optional art on the Why-Choose cards) is editable in the CMS —
    # before this, those images were hardcoded frontend imports and could only
    # be changed with a deploy.
    image = models.ImageField(
        upload_to=cms_upload_to("content/home"), blank=True, null=True,
        validators=[validate_cms_image],
    )
    image_url = models.URLField(
        blank=True, default="", help_text="Used if no image file is uploaded.",
    )
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["section", "order", "id"]
        verbose_name = "Homepage list item"

    def clean(self):
        super().clean()
        if not isinstance(self.pills, list):
            raise ValidationError({"pills": "Must be a JSON list."})

    def save(self, *args, **kwargs):
        self.body = clean_html_restricted(self.body)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"[{self.get_section_display()}] {self.title or self.stat_text or self.pk}"


class HomeFloater(StatusedContentModel):
    """A decorative floating badge/icon anchored to one of a section's
    pre-tested CSS slots. `slot` is deliberately constrained per-section
    (see SLOT_CHOICES_BY_SECTION) and unique per section so two floaters can
    never be positioned on top of each other — there is no coordinate field
    for an editor to get wrong."""

    section = models.CharField(
        max_length=24, choices=HomeSection.choices, db_index=True,
    )
    slot = models.CharField(max_length=20)
    icon = models.CharField(max_length=40, blank=True, default="")
    label = models.CharField(max_length=60, blank=True, default="")
    sublabel = models.CharField(max_length=80, blank=True, default="")

    SLOT_CHOICES_BY_SECTION = {
        HomeSection.HERO: ["cap", "book", "play"],
        HomeSection.WHY_CHOOSE: ["b_tl", "b_tr", "b_bl"],
        HomeSection.COLLABORATE: ["top", "bottom"],
    }

    class Meta:
        ordering = ["section", "slot"]
        verbose_name = "Homepage floater"
        constraints = [
            models.UniqueConstraint(
                fields=["section", "slot"], name="content_homefloater_unique_slot",
            ),
        ]

    def clean(self):
        super().clean()
        allowed = self.SLOT_CHOICES_BY_SECTION.get(self.section, [])
        if self.slot not in allowed:
            allowed_text = allowed or "(none — this section has no floater slots)"
            raise ValidationError({
                "slot": f"'{self.slot}' is not a valid slot for section "
                        f"'{self.section}'. Allowed: {allowed_text}",
            })

    def __str__(self):
        return f"[{self.get_section_display()}] {self.slot}"


# ─────────────────────────────────────────────────────────────────
#  Blog revision history
# ─────────────────────────────────────────────────────────────────

class BlogRevision(models.Model):
    """A snapshot of a BlogPost's body taken right before an admin update
    overwrites it (see BlogPostAdminViewSet.perform_update). This is the real
    undo path for the block editor and its legacy-post importer —
    body_html_source is NOT a backup, since save() reassigns it from the
    incoming payload on every write, before sanitization runs; it is the
    pre-sanitizer copy of the CURRENT save, not the previous version.

    No pruning/retention policy — text fields, one row per edit, deliberately
    unbounded. A 53KB hand-authored chapter losing its history to a size cap
    would defeat the point."""
    post = models.ForeignKey(BlogPost, on_delete=models.CASCADE, related_name="revisions")
    body_html = models.TextField(blank=True, default="")
    body_blocks = models.JSONField(default=list, blank=True)
    body_theme = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
    )
    # Free text, e.g. "before legacy-HTML→blocks import" — optional context
    # for why this snapshot was taken, shown in the revision list.
    reason = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["post", "created_at"])]

    def __str__(self):
        return f"Revision of {self.post_id} @ {self.created_at:%Y-%m-%d %H:%M}"


# ─────────────────────────────────────────────────────────────────
#  Editor-uploaded images (rich-text body content, not a cover/logo)
# ─────────────────────────────────────────────────────────────────

class ContentImage(TimeStampedModel):
    """An image dropped into a rich-text editor body (blog/homepage). Not
    owned by any single BlogPost/HomeContentBlock — one post can embed
    several, and deleting the post shouldn't cascade-delete an image that
    might still be referenced elsewhere in its body_html_source history."""
    file = models.ImageField(
        upload_to=cms_upload_to("content/editor", dated=True),
        validators=[validate_cms_image],
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True,
    )
    alt_text = models.CharField(max_length=255, blank=True, default="")
    title = models.CharField(max_length=255, blank=True, default="")
    # design_handoff_content_studio Phase 4. The filename as the person who
    # uploaded it knows it — `file.name` is the storage path, which is
    # timestamped and useless for recognising a picture in a grid.
    original_name = models.CharField(max_length=200, blank=True, default="")
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    # Crop/thumbnail focal point as a fraction of image width/height
    # (0.0-1.0 each). No consumer reads these yet — forward-looking field
    # for a future smart-crop/thumbnail renderer; safe to leave null today.
    focal_x = models.FloatField(null=True, blank=True)
    focal_y = models.FloatField(null=True, blank=True)

    def __str__(self):
        return self.file.name

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.file and (self.width is None or self.height is None):
            self.width, self.height = self.file.width, self.file.height
            super().save(update_fields=["width", "height"])


# ─────────────────────────────────────────────────────────────────
#  Content Studio: revision history + per-author drafts
#  (design_handoff_content_studio Phase 1)
# ─────────────────────────────────────────────────────────────────


class ContentRevision(models.Model):
    """A snapshot of a CMS row taken immediately BEFORE a change is applied.

    Generic across every content model, which is what lets the History screen
    and its Undo work from one feed instead of one feed per table.

    Note: Distinct from ``BlogRevision`` above, deliberately. That one is
    blog-only, body-only, written from ``BlogPostAdminViewSet.perform_update``,
    and its docstring states its unbounded retention is intentional. Do not
    fold the two together: the block editor and its legacy-HTML importer both
    depend on ``BlogRevision``'s exact shape, and the pruning policy here would
    silently start deleting hand-authored chapter history.

    Note: Written by ``content.revisions.record_revision``, called explicitly from
    the admin views — NEVER from a ``post_save`` signal. A signal fires during
    migrations, during ``seed_content`` / ``_homepage_seed_data`` (~150 rows in
    one run), and on the public site's own writes, which would fill the History
    screen with entries no human caused.
    """

    RETENTION_PER_OBJECT = 50

    ACTION_CREATED = "created"
    ACTION_UPDATED = "updated"
    ACTION_PUBLISHED = "published"
    ACTION_HIDDEN = "hidden"
    ACTION_DELETED = "deleted"
    ACTION_RESTORED = "restored"
    ACTION_CHOICES = [
        (ACTION_CREATED, "Created"),
        (ACTION_UPDATED, "Updated"),
        (ACTION_PUBLISHED, "Published"),
        (ACTION_HIDDEN, "Hidden"),
        (ACTION_DELETED, "Deleted"),
        (ACTION_RESTORED, "Restored"),
    ]

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    target = GenericForeignKey("content_type", "object_id")

    # The row as it was BEFORE this change. Restore re-applies this.
    snapshot = models.JSONField(default=dict, blank=True)
    action = models.CharField(max_length=16, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="content_revisions",
    )
    # Free text shown in the feed, e.g. "Restored the 12 Aug version".
    note = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["content_type", "object_id", "-created_at"]),
        ]
        verbose_name = "Content revision"

    def __str__(self):
        return f"{self.action} {self.content_type.model}#{self.object_id}"


class ContentDraft(models.Model):
    """Unpublished edits sitting on top of a live row.

    Keyed per (object, author) so two people editing the homepage at once do
    not silently overwrite each other — each sees their own pending changes
    and publishes them independently.

    ``payload`` holds ONLY the changed fields, not the whole row. That matters:
    publishing applies the payload onto whatever the row looks like at publish
    time, so a field someone else changed in the meantime survives instead of
    being reverted by a stale full-row copy.
    """

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    target = GenericForeignKey("content_type", "object_id")

    payload = models.JSONField(default=dict, blank=True)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="content_drafts",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["content_type", "object_id", "author"],
                name="uniq_contentdraft_object_author",
            ),
        ]
        indexes = [
            models.Index(fields=["content_type", "object_id"]),
        ]
        ordering = ["-updated_at"]
        verbose_name = "Content draft"

    def __str__(self):
        who = self.author_id or "anonymous"
        return f"draft on {self.content_type.model}#{self.object_id} by {who}"

    @property
    def change_count(self):
        """Powers the '3 unpublished edits' chip in the publish bar."""
        return len(self.payload or {})


class MediaUsage(models.Model):
    """Where one library picture is actually used.

    design_handoff_content_studio Phase 4. This is the entire point of the
    Pictures screen: "used on 2 pages" is a fact nobody could establish before,
    because an image lived on the row that owned it and nothing recorded the
    reverse direction.

    It is also what makes deletion safe — a delete that would blank a live page
    is refused with the list of pages using it, rather than silently breaking
    them.

    Kept generic rather than a reverse FK per owner because the owners span
    six models today (``BlogPost.cover``, ``ShowcaseCourse.image``,
    ``HomeContentBlock.image``, ``HomeListItem.image``, ``courses.Course``'s
    ``thumbnail`` and ``courses.Board.logo``) and will span more.

    Note: ``object_id`` is a CharField, NOT the PositiveIntegerField this shipped
    with. The four original owners all live in ``content`` and have integer
    PKs; ``courses.Course`` and ``courses.Board`` have **UUID** primary keys,
    which cannot be stored in an integer column at all. Widening it is what
    lets one library index pictures across both apps. Always write
    ``str(obj.pk)`` — a raw int and its string form are different rows to the
    unique constraint, which would let the same usage be recorded twice and
    make the delete guard's count wrong.
    """

    asset = models.ForeignKey(
        ContentImage, on_delete=models.CASCADE, related_name="usages",
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.CharField(max_length=64)
    target = GenericForeignKey("content_type", "object_id")
    # Which field on the owner points at this picture. Part of the key, so one
    # row using the same image in two fields counts as two usages.
    field_name = models.CharField(max_length=60)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["asset", "content_type", "object_id", "field_name"],
                name="uniq_mediausage_asset_target_field",
            ),
        ]
        indexes = [models.Index(fields=["content_type", "object_id"])]
        verbose_name = "Picture usage"

    def __str__(self):
        return f"{self.asset_id} on {self.content_type.model}#{self.object_id}.{self.field_name}"


class ContactMessage(models.Model):
    """One message sent through the public /contact form.

    The redesigned contact page (design handoff "ShikshaContact.html") ships a
    full enquiry form. The handoff itself only faked success in the browser and
    threw the message away, which on a live site means a visitor is told "we
    got it" while nobody ever sees it. This model is the durable half of the
    fix: every submission is a row here first, and only then do we *try* to
    email the team. If the email fails the row still exists, so the enquiry is
    recoverable from the admin — the reverse (email-only, no row) loses it.

    Deliberately NOT a `Notification` / `Activity`: those are addressed to a
    ShikshaCom *account*, and the sender here is an anonymous visitor with no
    user row at all.
    """

    class Role(models.TextChoices):
        STUDENT = "student", "Student"
        PARENT = "parent", "Parent or guardian"
        TEACHER = "teacher", "Teacher or tutor"
        SCHOOL = "school", "School or institution"
        OTHER = "other", "Other"

    class Topic(models.TextChoices):
        ADMISSIONS = "admissions", "Admissions & course enquiry"
        SUPPORT = "support", "Student support"
        PARTNERSHIPS = "partnerships", "Schools & partnerships"
        CAREERS = "careers", "Careers at ShikshaCom"
        FEEDBACK = "feedback", "Feedback or something else"

    class Status(models.TextChoices):
        NEW = "new", "New"
        IN_PROGRESS = "in_progress", "In progress"
        CLOSED = "closed", "Closed"

    name = models.CharField(max_length=120)
    # Optional since the Admission Abroad lead form (the board's "Get
    # admission help" / "Talk to counsellor" modal) makes MOBILE the
    # required contact method and email the optional one — the reverse of
    # the original /contact page. Still validated as a real address when
    # given; only a blank submission is now allowed.
    email = models.EmailField(blank=True)
    # Optional on the form, so blank rather than null — this is a CharField and
    # the codebase's convention is "" for absent text, never NULL.
    phone = models.CharField(max_length=40, blank=True)
    role = models.CharField(max_length=20, choices=Role.choices)
    topic = models.CharField(max_length=20, choices=Topic.choices)
    message = models.TextField()

    # The form's consent checkbox is required to submit, so this is always True
    # on creation. Stored as a TIMESTAMP rather than a boolean because the only
    # reason to keep it is to be able to answer "when did they agree?" — a bare
    # True that is true on every row answers nothing.
    consented_at = models.DateTimeField()

    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.NEW, db_index=True,
    )
    # Free-text scratchpad for whoever picks the enquiry up. Not shown to the
    # sender anywhere — there is no logged-in sender to show it to.
    handled_note = models.TextField(blank=True)

    # Anti-abuse forensics only. This is the sole unauthenticated write path on
    # the public site besides the notify-me endpoints, and an IP is the only
    # thing tying a spam run together once the throttle has been evaded from a
    # pool of addresses. Nullable because a misconfigured proxy can leave
    # REMOTE_ADDR unset, and losing the enquiry over that would be absurd.
    submitted_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "-created_at"])]
        verbose_name = "Contact message"

    def __str__(self):
        return f"{self.name} <{self.email}> — {self.get_topic_display()}"


class NewsletterSubscriber(models.Model):
    """An email address collected by the /contact page's closing CTA band.

    Exists for the same reason as ContactMessage: the design handoff shipped a
    subscribe box that printed "You are on the list" and stored nothing. This
    at least makes that sentence true.

    Deliberately minimal — an address, when it arrived, and whether it is still
    wanted. There is no campaign/segment model here because nothing sends to
    this list yet; adding one now would be inventing a product. What this DOES
    guarantee is that the addresses are not lost in the meantime.

    ``unsubscribed_at`` rather than a hard delete: re-subscribing must not be
    able to silently resurrect someone who opted out, and proving that an
    address asked to be removed is the whole point of keeping the row.
    """

    email = models.EmailField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)
    submitted_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Newsletter subscriber"

    def __str__(self):
        state = "unsubscribed" if self.unsubscribed_at else "subscribed"
        return f"{self.email} ({state})"


# ── Landing-page demo videos ──────────────────────────────────────

class DemoVideo(StatusedContentModel):
    """A short product walkthrough offered from the public landing page.

    Two rows today — "create your account" and "get back in" — surfaced by
    shiksha-frontend's floating demo button. Deliberately its own small model
    rather than the usual HomeContentBlock/HomeListItem reuse, because every
    field here is video-specific and neither of those has anywhere to put a
    Bunny guid. Squeezing one into ``HomeListItem.cta_href`` (the only spare
    string) would have made a link field secretly mean "video id", which is
    the sort of overload nobody finds again.

    ``bunny_video_id`` is pasted in by an admin after uploading through the
    Bunny dashboard. There is no upload endpoint here on purpose: the two
    existing upload flows (``skills/views_intro_video.py``,
    ``courses/views_recordings.py``) exist because *users* upload on those
    paths. Two marketing clips replaced once a year do not justify a third
    copy of that three-step TUS handshake.

    ``duration_seconds``, ``thumbnail_url`` and ``bunny_status`` are NOT typed
    in by hand — they are synced from Bunny by ``manage.py sync_demo_videos``.
    The design mockup for this feature hardcoded "0:40" and "0:28" for clips
    that were really 0:54 and 0:18, which is exactly what hand-entered
    durations drift into. Null duration means "not known yet", never zero:
    Bunny reports ``length: 0`` until it has finished processing, and the sync
    coerces that to None rather than publishing a "0:00" label.

    ``bunny_status`` is what makes a row publishable. Having a guid only means
    *a slot exists*, not that anything plays: a Bunny video can sit at status 2
    ("Processing") with ``storageSize: 0`` forever if the upload silently
    stored nothing. That happened on 2026-09-11 and put two menu entries on the
    public homepage that opened an empty player — precisely the failure this
    model's "withhold rows with no guid" rule was written to prevent, reached
    by the other route. Playability is now asserted, not assumed.
    """

    key = models.SlugField(
        max_length=40, unique=True,
        help_text="Stable identifier used by the frontend, e.g. signup / login. "
                  "Changing it re-points whichever card refers to it.",
    )
    title = models.CharField(max_length=80)
    blurb = models.CharField(
        max_length=120, blank=True, default="",
        help_text="One line under the title, e.g. “Create your account”.",
    )
    bunny_video_id = models.CharField(
        max_length=255, blank=True, default="",
        help_text="Bunny Stream guid. Until this is set the video is hidden "
                  "from the site even when published.",
    )
    duration_seconds = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Synced from Bunny by `manage.py sync_demo_videos`. "
                  "Leave blank — anything typed here is overwritten.",
    )
    thumbnail_url = models.URLField(
        blank=True, default="",
        help_text="Synced from Bunny by `manage.py sync_demo_videos`.",
    )
    bunny_status = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="Bunny's encoding status, synced by "
                  "`manage.py sync_demo_videos`. The site only shows a clip "
                  "once this reads 4 (Finished) — a guid alone does not mean "
                  "anything plays. Run the sync after uploading.",
    )
    order = models.PositiveSmallIntegerField(default=0)

    # Bunny's encoding states: 0 Created, 1 Uploaded, 2 Processing,
    # 3 Transcoding, 4 Finished, 5 Error, 6 UploadFailed.
    BUNNY_FINISHED = 4

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "Landing demo video"

    @property
    def is_playable(self):
        """True when this row would actually play for a visitor.

        Needs all three: a guid, a configured library, and Bunny confirming the
        encode finished. Read by the admin so an editor can see *why* a
        published row is not on the site.
        """
        return bool(self.embed_url()) and self.bunny_status == self.BUNNY_FINISHED

    def embed_url(self):
        """Playable Bunny embed URL, or None if this row has no video yet.

        A method, not a property, to match ``skills`` — four of that app's five
        call sites are hand-rolled dicts where a property silently serialises
        as a bound-method repr.

        Unsigned, like ``skills/models.py:intro_video_embed_url``. These clips
        are public marketing on an anonymous, cached endpoint, so a signed URL
        with a 4-hour expiry (``config.bunny_signing.bunny_embed_url``) would
        be cached past its own expiry and start 403ing. Guards
        ``BUNNY_LIBRARY_ID`` explicitly — it has no default and is ``None``
        when unset, which would otherwise render a working iframe pointed at
        ``.../None/<guid>``.
        """
        if not (self.bunny_video_id and settings.BUNNY_LIBRARY_ID):
            return None
        return f"{settings.BUNNY_EMBED}/{settings.BUNNY_LIBRARY_ID}/{self.bunny_video_id}"

    def __str__(self):
        return f"{self.title} ({self.key})"


# ── Redirects (design_handoff_admin_counsellor, Admin v2 Phase 5) ─────────

class Redirect(models.Model):
    """One old path → one new path, for links that have already escaped.

    Why this is A model and not nginx config, and not django middleware
    ──────────────────────────────────────────────────────────────────
    The public site is a React SPA. nginx serves `index.html` for every
    unmatched path, so a Django middleware — including
    `django.contrib.redirects` — **never sees** `/old-course-slug`: the
    request is answered by the static server before Django is consulted.
    The only place that knows the URL failed is the SPA's own catch-all
    route, so the SPA asks `GET /api/content/redirects/resolve/` before it
    renders a 404.

    That also means these are **client-side** redirects. They fix the visitor
    experience and internal links; they do NOT pass PageRank the way a 301
    from the origin would. Said plainly here so nobody reports it as a bug:
    `permanent` controls the wording the SPA uses and is the flag to honour
    if these are ever promoted into nginx or an edge worker.

    The problem this exists for is real and documented: `Course.slug` is
    derived from the title on first save and **never re-derived on rename**
    (see the workspace CLAUDE.md). Renaming a course leaves every shared link
    to its old slug dead, with nothing an admin can do about it until now.
    """

    from_path = models.CharField(
        max_length=300,
        unique=True,
        db_index=True,
        help_text="The dead path, including the leading slash — e.g. /courses/old-name",
    )
    to_path = models.CharField(
        max_length=300,
        help_text="Where it should go instead. A site path, or a full URL for off-site.",
    )
    # 301 vs 302. Default permanent: the overwhelming case is a rename, and a
    # temporary redirect for a permanent move is the one that ages badly.
    permanent = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)

    # Evidence that a redirect is earning its place. A rule with zero hits a
    # year after a rename is a rule you can retire; one with thousands says
    # the old link is still in circulation.
    hits = models.PositiveIntegerField(default=0, editable=False)
    last_hit_at = models.DateTimeField(null=True, blank=True, editable=False)

    note = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="content_redirects",
    )

    class Meta:
        ordering = ["from_path"]
        verbose_name = "Redirect"

    def __str__(self):
        return f"{self.from_path} → {self.to_path}"

    @staticmethod
    def normalise(path):
        """One spelling per path, so a lookup cannot miss on punctuation.

        `/A/B/`, `/a/b` and `a/b?x=1` are the same destination as far as a
        redirect rule is concerned. Lower-cased, query and fragment dropped,
        trailing slash removed (except for the root), leading slash forced.
        """
        if not path:
            return ""
        p = str(path).strip().split("#")[0].split("?")[0]
        if not p.startswith("/"):
            p = "/" + p
        p = p.rstrip("/") or "/"
        return p.lower()

    def save(self, *args, **kwargs):
        self.from_path = self.normalise(self.from_path)
        # `to_path` is only normalised when it is a site path; an off-site URL
        # must keep its scheme, case and query string intact.
        if not self.to_path.lower().startswith(("http://", "https://")):
            self.to_path = self.normalise(self.to_path)
        return super().save(*args, **kwargs)
