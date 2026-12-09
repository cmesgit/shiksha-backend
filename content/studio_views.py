"""Content Studio API — history, per-author drafts, and publishing.

design_handoff_content_studio Phase 1b. Kept out of ``admin_views.py`` because
that file is already 460 lines of straightforward CRUD and none of this is
CRUD: these are the workflow endpoints the split page editor needs.

Mounted under the app's existing prefix, so the real paths are
``/api/content/admin/…`` — NOT ``/admin/content/…`` as the handoff spec and all
five of its scaffolds assume.

A "page" is not a model. The homepage is a set of ``HomeContentBlock`` rows
keyed by ``HomeSection``, so a page-level draft is really one ``ContentDraft``
per section row per author, aggregated on read. ``PAGES`` below is the only
place that mapping lives.
"""
from datetime import datetime, timedelta
from urllib.parse import urlencode

from django.core.exceptions import FieldDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from django.contrib.contenttypes.models import ContentType

from .admin_serializers import HomeContentBlockAdminSerializer
from .models import (
    LIST_CONTENT_ELSEWHERE, SECTION_WITH_CARD_CAP, SECTIONS_WITH_LIST_ITEMS,
    ContentDraft, ContentRevision, HomeContentBlock, HomeFloater, HomeSection,
    HomeSectionOrder, PublishStatus,
)
from .permissions import IsStudioEditor
from .revisions import record_revision, restore_revision, snapshot_of

# ── The page registry ─────────────────────────────────────────────
# Only the homepage today. Other pages follow the same shape: a section enum
# plus the model whose rows carry each section's copy.
PAGES = {
    "home": {
        "label": "Home page",
        "url": "/",
        "sections": HomeSection,
        "model": HomeContentBlock,
    },
}


def _page_or_404(key):
    page = PAGES.get(key)
    if page is None:
        from django.http import Http404
        raise Http404(f"No page named {key!r}")
    return page


# `section` is the row's identity, not its content, and it is UNIQUE. A draft
# that sets it passes the whitelist, then raises IntegrityError inside the
# atomic publish — and because the rollback takes `draft.delete()` with it, the
# draft survives and every later publish fails identically. The page becomes
# permanently unpublishable until someone deletes the row by hand. Excluded
# explicitly rather than inherited from the CRUD serializer, which has every
# reason to expose `section` and no reason to know about drafts.
_DRAFT_PROTECTED_FIELDS = {"section"}


def _editable_fields(model):
    """Field names a draft payload may set.

    Whitelisted from the admin serializer rather than the model, so a draft can
    never write a field the admin API itself refuses to expose (ids, timestamps,
    and anything deliberately read-only).
    """
    ser = HomeContentBlockAdminSerializer()
    return {
        name for name, field in ser.fields.items()
        if not field.read_only and hasattr(model, name)
        and name not in _DRAFT_PROTECTED_FIELDS
    }


def _field_errors(instance, values):
    """Validate draft values against the model's own field validators.

    Returns ``{field: message}`` for anything that would not survive a save.

    This runs on both the draft PUT and the publish. Without it an over-length
    or malformed value is accepted happily, then reaches ``block.save()``:
    sqlite shrugs, but prod is Postgres, which raises ``DataError`` from inside
    the atomic publish. Same permanent-lock consequence as a bad `section`
    above, so the value is refused at the point the editor can still see which
    field they broke.
    """
    errors = {}
    for name, value in values.items():
        try:
            field = instance._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        try:
            field.clean(value, instance)
        except DjangoValidationError as exc:
            errors[name] = " ".join(exc.messages)
    return errors


class StudioPagination(PageNumberPagination):
    page_size = 30
    page_size_query_param = "page_size"
    max_page_size = 100


# ── What the inbox and calendar look at ───────────────────────────
# Only two models carry `publish_at` (they inherit PublishableModel), so only
# those two can be *scheduled*. The six StatusedContentModel models have status
# but no publish time — they can be drafts or in review, never "publishing on
# Tuesday". Keeping that distinction explicit here stops the calendar from
# quietly pretending a homepage section has a publish date.
STALE_DRAFT_DAYS = 7


def _schedulable():
    from .models import BlogPost, CurrentAffair
    return [
        (BlogPost, "post", "Post", lambda o: f"/content/blogs/{o.id}"),
        (CurrentAffair, "affair", "Current affair", lambda o: "/content?tab=affairs"),
    ]


def _reviewable():
    """Everything that can sit in draft or review, schedulable or not."""
    from .models import (
        Announcement, BlogPost, CurrentAffair, FAQItem, HomeContentBlock,
        HomeFloater, HomeListItem, ShowcaseCourse,
    )
    return [
        (BlogPost, "post", "Post", lambda o: f"/content/blogs/{o.id}", "title"),
        (CurrentAffair, "affair", "Current affair", lambda o: "/content?tab=affairs", "title"),
        (FAQItem, "answer", "Answer", lambda o: "/content/questions", "question"),
        (Announcement, "notice", "Notice", lambda o: "/content/questions?tab=notices", "message"),
        # /content?tab=showcase is not in ContentPanel's tab list and not in its
        # redirect map either, so it silently fell through to Blog Posts.
        (ShowcaseCourse, "card", "Course card", lambda o: "/content/cards", "title"),
        (HomeContentBlock, "page", "Page section", lambda o: "/content/pages/home", "heading"),
        (HomeListItem, "page", "Page list item", lambda o: "/content/pages/home", "title"),
        (HomeFloater, "page", "Page floater", lambda o: "/content?tab=home", "label"),
    ]


def _title_of(obj, field):
    return (getattr(obj, field, "") or "").strip() or str(obj)[:80]


class InboxView(APIView):
    """GET /api/content/admin/inbox/ — the home screen's "Needs you" card.

    Three sources, each a different kind of waiting work:
      * publishing_today — scheduled to go live before midnight
      * awaiting_you     — sitting in review
      * stale_drafts     — a draft nobody has touched in a week

    Every item carries a deep link, because a to-do you cannot click is just
    a reminder.
    """

    permission_classes = [IsStudioEditor]

    def get(self, request):
        now = timezone.now()
        local = timezone.localtime(now)
        day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        stale_before = now - timedelta(days=STALE_DRAFT_DAYS)

        publishing_today = []
        for model, kind, label, link in _schedulable():
            for obj in model.objects.filter(
                status=PublishStatus.PUBLISHED,
                publish_at__gte=day_start, publish_at__lt=day_end,
            )[:10]:
                publishing_today.append({
                    "kind": kind, "kind_label": label,
                    "title": _title_of(obj, "title"),
                    "reason": f"Goes live at {timezone.localtime(obj.publish_at):%-I:%M %p}",
                    "state": "scheduled",
                    "url": link(obj),
                    "at": obj.publish_at,
                })

        awaiting_you, stale_drafts = [], []
        for model, kind, label, link, title_field in _reviewable():
            for obj in model.objects.filter(status=PublishStatus.REVIEW)[:10]:
                awaiting_you.append({
                    "kind": kind, "kind_label": label,
                    "title": _title_of(obj, title_field),
                    "reason": "Someone asked you to look at this",
                    "state": "review",
                    "url": link(obj),
                    "at": obj.updated_at,
                })
            for obj in model.objects.filter(
                status=PublishStatus.DRAFT, updated_at__lt=stale_before,
            )[:10]:
                days = (now - obj.updated_at).days
                stale_drafts.append({
                    "kind": kind, "kind_label": label,
                    "title": _title_of(obj, title_field),
                    "reason": f"Draft, untouched for {days} days",
                    "state": "stale",
                    "url": link(obj),
                    "at": obj.updated_at,
                })

        groups = [
            {"key": "publishing_today", "label": "Publishing today", "items": publishing_today},
            {"key": "awaiting_you", "label": "Someone asked you", "items": awaiting_you},
            {"key": "stale_drafts", "label": "Forgotten drafts", "items": stale_drafts},
        ]
        return Response({
            "groups": groups,
            "total": sum(len(g["items"]) for g in groups),
            "stale_after_days": STALE_DRAFT_DAYS,
        })


class CalendarView(APIView):
    """GET /api/content/admin/calendar/?from=&to= — the "This week" grid.

    Only the two schedulable models appear. A date with nothing on it still
    comes back, so the client renders seven cells without inventing the gaps.
    """

    permission_classes = [IsStudioEditor]

    def get(self, request):
        today = timezone.localtime(timezone.now()).date()
        start = _parse_date(request.query_params.get("from")) or (
            today - timedelta(days=today.weekday())
        )
        end = _parse_date(request.query_params.get("to")) or (start + timedelta(days=6))
        if end < start:
            start, end = end, start
        # A runaway range would scan the whole table; a quarter is plenty for
        # any calendar the screen can draw.
        end = min(end, start + timedelta(days=92))

        by_day = {
            (start + timedelta(days=i)).isoformat(): []
            for i in range((end - start).days + 1)
        }

        for model, kind, label, link in _schedulable():
            for obj in model.objects.filter(
                publish_at__date__gte=start, publish_at__date__lte=end,
            )[:200]:
                day = timezone.localtime(obj.publish_at).date().isoformat()
                if day in by_day:
                    by_day[day].append({
                        "kind": kind, "kind_label": label,
                        "title": _title_of(obj, "title"),
                        "status": obj.status,
                        "url": link(obj),
                        "at": obj.publish_at,
                    })

        return Response({
            "from": start.isoformat(),
            "to": end.isoformat(),
            "today": today.isoformat(),
            "days": [
                {"date": d, "items": by_day[d]} for d in sorted(by_day)
            ],
        })


def _parse_date(raw):
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


# ── ⌘K search ─────────────────────────────────────────────────────

class StudioSearchView(APIView):
    """GET /api/content/admin/search/?q= — one box across every content type.

    Returns a flat list of ``{kind, title, where, url}`` because the palette
    renders one ranked list, not per-type sections. ``url`` is an admin-app
    route, not an API path — the palette navigates straight there.

    Deliberately spans two Django apps: labels are ``content.ContentTag`` AND
    ``courses.CourseCategory``, which is the merge the Labels screen makes
    visible in Phase 7. The category half is what puts the seven competitive
    exams in the navbar, so it belongs in a CMS search box.
    """

    permission_classes = [IsStudioEditor]
    PER_KIND = 5

    def get(self, request):
        from courses.models import CourseCategory

        from .models import BlogPost, ContentImage, ContentTag, FAQItem

        q = (request.query_params.get("q") or "").strip()
        if len(q) < 2:
            return Response({"results": [], "query": q})

        results = []

        for post in BlogPost.objects.filter(title__icontains=q)[:self.PER_KIND]:
            results.append({
                "kind": "post", "kind_label": "Post",
                "title": post.title,
                "where": f"/{post.slug}",
                "url": f"/content/blogs/{post.id}",
                "status": post.status,
            })

        for faq in FAQItem.objects.filter(question__icontains=q)[:self.PER_KIND]:
            results.append({
                "kind": "answer", "kind_label": "Answer",
                "title": faq.question,
                # Several FAQPage labels already end in "page" ("General / FAQ
                # page"), so appending it unconditionally reads "… page page".
                "where": faq.get_page_display(),
                "url": "/content/questions",
                "status": faq.status,
            })

        for block in HomeContentBlock.objects.filter(
            heading__icontains=q
        )[:self.PER_KIND]:
            results.append({
                "kind": "page", "kind_label": "Page section",
                "title": block.heading or block.get_section_display(),
                "where": f"Home page · {block.get_section_display()}",
                "url": "/content/pages/home",
                "status": block.status,
            })

        for tag in ContentTag.objects.filter(name__icontains=q)[:self.PER_KIND]:
            results.append({
                "kind": "label", "kind_label": "Label",
                "title": tag.name,
                "where": "Blog tag",
                "url": "/content/labels",
            })

        for cat in CourseCategory.objects.filter(name__icontains=q)[:self.PER_KIND]:
            results.append({
                "kind": "label", "kind_label": "Label",
                "title": cat.name,
                "where": f"Course category · {cat.get_group_display()}",
                "url": "/content/labels",
            })

        for img in ContentImage.objects.filter(
            Q(original_name__icontains=q) | Q(title__icontains=q)
            | Q(alt_text__icontains=q) | Q(file__icontains=q)
        )[:self.PER_KIND]:
            results.append({
                "kind": "picture", "kind_label": "Picture",
                "title": img.title or img.file.name.rsplit("/", 1)[-1],
                "where": f"{img.width or '?'} × {img.height or '?'}",
                "url": "/content/pictures",
            })

        return Response({"results": results, "query": q, "count": len(results)})


# ── Competitive exam readiness ────────────────────────────────────
#
# Note: An exam is a COURSE, not a board. Two representations exist:
# `Course.kind="COACHING"` + a CourseCategory whose group is "competitive"
# (real), and `Board.board_type=COMPETITIVE` (zero rows, dead capability).
# This builds on the first.
#
# Note: The competitive check is `content.admin_serializers._is_competitive`,
# reused rather than reimplemented. It tests BOTH signals because they can
# disagree — `create_competitive_courses` skips the category link with a
# warning when categories were never seeded, yielding a COACHING course with
# no group. Keying on either alone misses exactly the misfiled ones.

# The pipeline the screen draws. Each step is "done" purely from a count, so
# the screen can never claim progress the data doesn't support.
EXAM_STEPS = ["has_card", "subject_count", "chapter_count", "material_count", "quiz_count"]
EXAM_STEP_LABELS = ["Card", "Subjects", "Chapters", "Material", "Tests"]


class ExamReadinessView(APIView):
    """GET /api/content/admin/exams/readiness/

    How far each competitive exam has actually got. Every number is a real
    count — if it says zero subjects, there are zero subjects.
    """

    permission_classes = [IsStudioEditor]

    def get(self, request):
        from django.db.models import Count

        from courses.models import Course

        from .admin_serializers import _is_competitive
        from .models import ShowcaseCourse

        # Widen, then filter with the shared check — `kind` alone would miss a
        # course linked only by category, and vice versa.
        candidates = (
            Course.objects.filter(
                Q(kind="COACHING") | Q(categories__group="competitive")
            )
            .distinct()
            .prefetch_related("categories")
            .annotate(
                n_subjects=Count("subjects", distinct=True),
                n_chapters=Count("subjects__chapters", distinct=True),
            )
        )

        # `coming_soon_override` comes along because it is the SECOND source of
        # the visitor-facing "Coming soon" badge: on the homepage card it beats
        # the course's own status outright (courses/views.py:2329-2332). A
        # screen that claims to report what a visitor sees has to consult it,
        # or it is wrong about every overridden card.
        carded = set()
        card_override = {}
        for course_id, override in ShowcaseCourse.objects.filter(
            course__isnull=False,
        ).values_list("course_id", "coming_soon_override"):
            carded.add(course_id)
            if override is not None:
                # Several cards may point at one course. True wins: if any card
                # on the site says "Coming soon", some visitor is seeing it.
                card_override[course_id] = card_override.get(course_id) or override

        course_ids = [c.id for c in candidates]

        # Materials and quizzes live in other apps, so they can't join into the
        # annotate() above without multiplying its rows. Counting them per
        # course would be an N+1 — two extra queries per exam. One grouped
        # query each instead, regardless of how many exams there are.
        from materials.models import StudyMaterial
        from quizzes.models import Quiz

        materials_by_course = dict(
            StudyMaterial.objects
            .filter(subject__course_id__in=course_ids)
            .values_list("subject__course_id")
            .annotate(n=Count("id"))
        )
        quizzes_by_course = dict(
            Quiz.objects
            .filter(subject__course_id__in=course_ids)
            .values_list("subject__course_id")
            .annotate(n=Count("id"))
        )

        # `_is_competitive` queries `course.categories` when `kind` isn't
        # COACHING, which is another per-exam query. Resolve that half here in
        # one go; the helper stays the authority for the rest and short-circuits
        # on `kind` without touching the database.
        competitive_ids = set(
            Course.objects.filter(
                id__in=course_ids, categories__group="competitive",
            ).values_list("id", flat=True)
        )

        exams = []
        for course in candidates:
            if course.id not in competitive_ids and not _is_competitive(course):
                continue

            material_count = materials_by_course.get(course.id, 0)
            quiz_count = quizzes_by_course.get(course.id, 0)

            # Note: A DRAFT or ARCHIVED course is not in the navbar, whatever its
            # kind says. Prod carries two such rows ("hy", a stray "NEET"), and
            # counting them as live made the screen claim nine exams were
            # published when seven were. Reporting it beats deleting the rows:
            # both turned out to own real related data (a Batch, a CourseDetail).
            published = course.status in (
                Course.STATUS_PUBLISHED, Course.STATUS_COMING_SOON,
            )

            counts = {
                "has_card": 1 if course.id in carded else 0,
                "subject_count": course.n_subjects,
                "chapter_count": course.n_chapters,
                "material_count": material_count,
                "quiz_count": quiz_count,
            }
            # Derived server-side, never stored: a stored flag would drift the
            # moment someone added a subject through the course editor.
            #
            # Note: "Published but empty" and "Coming soon" are DIFFERENT THINGS and
            # this used to conflate them:
            #
            #     state = "live" if subjects and material else "coming_soon"
            #
            # consulted neither `Course.status` nor enrolment, so a PUBLISHED
            # exam with a paying enrolled student and no StudyMaterial rows was
            # labelled "Coming soon" — while visitors saw it as an ordinary
            # published course, because every other coming-soon label in the
            # platform keys strictly on `status == COMING_SOON`
            # (courses/views.py:1914, :2121, :2202, :2332). COMING_SOON is its
            # own Course.status value, which is exactly why borrowing the word
            # for "published but has nothing in it" made the label lie.
            #
            # Emptiness is still worth shouting about — it is the whole point of
            # the screen — it just isn't the same claim, so it gets its own
            # state and its own wording.
            has_content = (
                counts["subject_count"] > 0 and counts["material_count"] > 0
            )
            if not published:
                # DRAFT / ARCHIVED: a visitor cannot reach it at all, so no
                # visitor-facing label applies. The row keeps its counts.
                state = "hidden"
            elif course.status == Course.STATUS_COMING_SOON:
                state = "coming_soon"
            elif has_content:
                state = "live"
            else:
                state = "empty"

            # What a visitor ACTUALLY sees, override included. Kept separate
            # from `state` so the screen never has to re-derive it.
            visitor_coming_soon = (
                card_override.get(course.id)
                if course.id in card_override
                else course.status == Course.STATUS_COMING_SOON
            )

            exams.append({
                "id": str(course.id),
                "course_status": course.status,
                "in_navbar": published,
                "visitor_coming_soon": bool(published and visitor_coming_soon),
                # True only when the card contradicts the course's own status —
                # the case where fixing `status` alone changes nothing on screen.
                "coming_soon_overridden": (
                    course.id in card_override
                    and card_override[course.id]
                    != (course.status == Course.STATUS_COMING_SOON)
                ),
                "slug": getattr(course, "slug", ""),
                "name": course.title,
                # Course.description, not short_description — the latter does
                # not exist, so getattr's default made every blurb blank while
                # the screen looked fine. (`blurb` belongs to CourseCategory.)
                "blurb": (getattr(course, "description", "") or "").strip()[:160],
                **counts,
                "steps": [
                    {"key": k, "label": lbl, "done": counts[k] > 0,
                     "count": counts[k]}
                    for k, lbl in zip(EXAM_STEPS, EXAM_STEP_LABELS)
                ],
                "state": state,
                "has_content": has_content,
                "edit_url": f"/courses?course={course.id}",
            })

        exams.sort(key=lambda e: (-sum(1 for s in e["steps"] if s["done"]), e["name"]))

        live = sum(1 for e in exams if e["state"] == "live")
        in_navbar = sum(1 for e in exams if e["in_navbar"])
        hidden = [e for e in exams if not e["in_navbar"]]
        # The one worth finishing first: furthest along, reachable, and still
        # missing content. Keyed on `has_content`, not on `state != "live"` —
        # a COMING_SOON exam that is fully stocked is finished work, and asking
        # someone to "set it up" again is the same category of lie as the
        # label above.
        suggested = next(
            (e["id"] for e in exams if e["in_navbar"] and not e["has_content"]),
            None,
        )

        return Response({
            "exams": exams,
            "pipeline": EXAM_STEP_LABELS,
            "summary": {
                "total": len(exams),
                "in_navbar": in_navbar,
                "not_published": len(hidden),
                "with_subjects": sum(1 for e in exams if e["subject_count"] > 0),
                # Scoped to what a visitor can actually reach. Counting the
                # unpublished rows here said "12 showing Coming soon" while
                # only 10 were on the site.
                #
                # This is now the literal answer to "how many visitors see the
                # words Coming soon", derived from status + card override — not
                # from content counts, which is what made it wrong.
                "coming_soon": sum(1 for e in exams if e["visitor_coming_soon"]),
                # Reachable, not labelled Coming soon, and there is nothing
                # inside. The number the screen exists to report.
                "empty": sum(1 for e in exams if e["state"] == "empty"),
                "live": live,
            },
            "suggested_id": suggested,
            # Quiz scheduling does not exist — Quiz has no start/availability
            # date at all. The setup rail marks that step blocked rather than
            # inviting someone to do something impossible.
            "scheduling_available": False,
        })


# ── Creating a competitive exam ────────────────────────────────────
#
# The readiness view above reports on exams that already exist. Nothing could
# CREATE one from the Studio: the empty state said "No competitive exams are
# set up" and offered nothing, and the four objects an exam needs
# (CourseCategory → Course → CourseDetail → ShowcaseCourse) lived on four
# screens across two sections of the dashboard, in no stated order.
#
# Note: Three things make an exam that looks created but is invisible, and all
# three are silent. They are why this is one transactional endpoint rather
# than a note in the docs telling someone to visit four screens:
#
#   1. The navbar and the catalog's competitive axis BOTH key on the category
#      link (courses/views.py PublicNavMenuView), not on kind="COACHING". A
#      COACHING course with no category is in neither.
#   2. Course.status defaults to DRAFT, which is below PUBLIC_COURSE_STATUSES.
#      The existing NewCourseWizard never sends status, so every exam it made
#      was invisible on the public site until someone separately found it in
#      the Courses screen and flipped it.
#   3. Course.slug is derived from the title on first save and never re-derived
#      on rename, and it is what the navbar emits as /courses/<slug>.

EXAM_STATUS_CHOICES = [
    {
        "value": "COMING_SOON",
        "label": "Coming soon",
        "consequence": "Listed in the navbar and the catalog, with a “Coming soon” "
                       "badge. Visitors can see it but not enrol.",
    },
    {
        "value": "PUBLISHED",
        "label": "Published",
        "consequence": "Fully live. Listed everywhere and open for enrolment.",
    },
    {
        "value": "DRAFT",
        "label": "Draft",
        "consequence": "Invisible to visitors. Not in the navbar, not in the "
                       "catalog, and its page cannot be reached.",
    },
]


class ExamOptionsView(APIView):
    """GET /api/content/admin/exams/options/

    Everything the create form needs, resolved server-side. The alternative is
    a frontend that hardcodes the status list, the icon keys and the category
    group string — all three of which are backend facts that have already
    drifted once.
    """

    permission_classes = [IsStudioEditor]

    def get(self, request):
        from courses.models import Course, CourseCategory

        from .models import ShowcaseCourse

        # Which competitive categories already carry a course. A category with
        # no course lists nothing, which is the single most common half-built
        # state on this data.
        used = set(
            Course.objects
            .filter(categories__group=CourseCategory.GROUP_COMPETITIVE)
            .values_list("categories__id", flat=True)
        )
        categories = [
            {
                "id": c.id,
                "name": c.name,
                "slug": c.slug,
                "blurb": c.blurb,
                "icon": c.icon,
                "display_order": c.display_order,
                "is_active": c.is_active,
                "has_course": c.id in used,
            }
            for c in CourseCategory.objects
            .filter(group=CourseCategory.GROUP_COMPETITIVE)
            .order_by("display_order", "name")
        ]

        icon_field = ShowcaseCourse._meta.get_field("icon")
        return Response({
            "categories": categories,
            "statuses": EXAM_STATUS_CHOICES,
            "icons": [{"value": v, "label": lbl} for v, lbl in icon_field.choices],
            "category_group": CourseCategory.GROUP_COMPETITIVE,
        })


class ExamCreateView(APIView):
    """POST /api/content/admin/exams/

    Creates a competitive exam end to end, in one transaction: the category
    (or links an existing one), the Course with kind=COACHING and a real
    status, its CourseDetail, and optionally the homepage showcase card.

    Everything or nothing. A partial exam is the failure mode this endpoint
    exists to remove — half of one is indistinguishable on screen from a
    finished one that simply is not listed.
    """

    permission_classes = [IsStudioEditor]

    def post(self, request):
        from django.utils.text import slugify

        from courses.models import Course, CourseCategory, CourseDetail

        from .admin_serializers import ShowcaseCourseAdminSerializer

        data = request.data or {}
        errors = {}

        name = (data.get("name") or "").strip()
        if not name:
            errors["name"] = "Give the exam a name."
        elif Course.objects.filter(title__iexact=name).exists():
            # Not a DB constraint — Course.title is not unique — but two
            # courses with one title is how this data got a duplicate NEET and
            # a stray "hy", and slugify() would hand the second one a
            # different slug than the obvious one.
            errors["name"] = f"A course called “{name}” already exists."

        status_value = (data.get("status") or "COMING_SOON").upper()
        if status_value not in {c["value"] for c in EXAM_STATUS_CHOICES}:
            errors["status"] = f"Unknown status {status_value!r}."

        # Category: either an existing id, or a name to create one from.
        category = None
        category_created = False
        raw_category = data.get("category") or {}
        category_id = raw_category.get("id")
        category_name = (raw_category.get("name") or "").strip()

        if category_id:
            category = CourseCategory.objects.filter(
                pk=category_id, group=CourseCategory.GROUP_COMPETITIVE,
            ).first()
            if category is None:
                errors["category"] = (
                    "No competitive category with that id. An exam must link to "
                    "a category in the 'competitive' group — that link, not "
                    "kind=COACHING, is what puts it in the navbar."
                )
        elif category_name:
            # CourseCategory.save() appends "-2" on a slug clash rather than
            # refusing, so a near-duplicate name silently creates a SECOND
            # category that lists nothing. Catch it here instead.
            if CourseCategory.objects.filter(
                slug=slugify(category_name)
            ).exists():
                errors["category"] = (
                    f"A category with the slug “{slugify(category_name)}” already "
                    "exists. Pick it from the list instead of creating a second one."
                )
        else:
            errors["category"] = "Choose a category or give a name for a new one."

        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        card_payload = data.get("card") or {}
        wants_card = bool(card_payload.get("create"))

        with transaction.atomic():
            if category is None:
                category = CourseCategory.objects.create(
                    name=category_name,
                    group=CourseCategory.GROUP_COMPETITIVE,
                    blurb=(raw_category.get("blurb") or "").strip(),
                    icon=(raw_category.get("icon") or "").strip(),
                    display_order=raw_category.get("display_order") or 0,
                    is_active=True,
                )
                category_created = True

            course = Course.objects.create(
                title=name,
                description=(data.get("description") or "").strip(),
                kind="COACHING",
                status=status_value,
                # A competitive course has no board, deliberately — see
                # create_competitive_courses and courses/tests_competitive_boards.
                board=None,
                price=data.get("price") or 0,
                subscription_duration_days=data.get("subscription_duration_days") or 365,
            )
            course.categories.set([category])

            detail_payload = data.get("detail") or {}
            detail = CourseDetail.objects.create(
                course=course,
                level=(detail_payload.get("level") or "").strip(),
                duration_weeks=detail_payload.get("duration_weeks") or 0,
                language=(detail_payload.get("language") or "English").strip(),
                syllabus=(detail_payload.get("syllabus") or "").strip(),
                requirements=(detail_payload.get("requirements") or "").strip(),
                highlights=(detail_payload.get("highlights") or "").strip(),
                includes=(detail_payload.get("includes") or "").strip(),
            )

            card = None
            if wants_card:
                # Only non-empty values go in. Several of these fields are
                # CharFields without blank=True but WITH a model default
                # (gradient_css, fact_line), so passing "" is not "leave it
                # alone" — it fails full_clean()'s blank check and 400s, while
                # omitting the key lets the default apply.
                card_data = {
                    "title": (card_payload.get("title") or name)[:120],
                    # level_label has no default and is not blank=True, so
                    # something has to be here. It is the chip on the
                    # thumbnail, e.g. "Foundation".
                    "level_label": (
                        card_payload.get("level_label") or "Competitive exam"
                    )[:40],
                    "icon": card_payload.get("icon") or "book",
                    "categories": ["competitive"],
                    "course": course.id,
                    "order": card_payload.get("order") or 0,
                    "status": card_payload.get("status") or "published",
                }
                for key in ("ribbon", "fact_line", "price_label", "tutor_name",
                            "gradient_css"):
                    value = (card_payload.get(key) or "").strip()
                    if value:
                        card_data[key] = value

                card_serializer = ShowcaseCourseAdminSerializer(data=card_data)
                # raise_exception so a bad card rolls the whole exam back rather
                # than leaving a course with a silently missing card.
                card_serializer.is_valid(raise_exception=True)
                card = card_serializer.save()

        return Response(
            {
                "course": {
                    "id": str(course.id),
                    "title": course.title,
                    "slug": course.slug,
                    "status": course.status,
                    "public_url": f"/courses/{course.slug}",
                },
                "category": {
                    "id": category.id,
                    "name": category.name,
                    "created": category_created,
                },
                "detail_id": detail.id,
                "card_id": card.id if card is not None else None,
                # What the exam still needs before it is genuinely live. The
                # readiness screen computes the same pipeline; repeating the
                # conclusion here means the create form can say what happens
                # next without a second round trip.
                "next_steps": self._next_steps(course, card),
                "in_navbar": status_value in ("PUBLISHED", "COMING_SOON"),
            },
            status=status.HTTP_201_CREATED,
        )

    def _next_steps(self, course, card):
        steps = []
        if course.status == "DRAFT":
            steps.append(
                "It is saved as a draft, so no visitor can see it yet. Set it to "
                "Coming soon or Published to list it."
            )
        if card is None:
            steps.append("Add a homepage card so it appears in Featured courses.")
        steps.append("Add subjects and chapters, then material, to make it live.")
        return steps


# ── Labels: tags and course categories on one screen ──────────────
#
# Note: The SCREEN is merged, not the tables. `content.ContentTag` and
# `courses.CourseCategory` stay separate models, for two independent reasons:
# merging them would touch the public blog filters, the navbar and the catalog
# for a cosmetic win, and they live in different Django apps, so no single
# migration owns both.
#
# Note: `CourseCategory.group` is essential. The `competitive` group is what
# puts the seven competitive exams in the navbar and on /courses. Merging or
# deleting one silently un-lists every exam, so both operations guard on it.

LABEL_TAG = "tag"
LABEL_CATEGORY = "category"


def _normalise(name):
    return " ".join((name or "").split()).casefold()


def _tag_usage(tag):
    return tag.blog_posts.count() + tag.current_affairs.count()


def _label_rows():
    """Both kinds, annotated with how often each is actually used."""
    from courses.models import CourseCategory

    from .models import ContentTag

    rows = []
    for tag in ContentTag.objects.prefetch_related("blog_posts", "current_affairs"):
        rows.append({
            "id": tag.id, "kind": LABEL_TAG, "kind_label": "Blog tag",
            "name": tag.name, "slug": tag.slug,
            "usage_count": _tag_usage(tag),
            "usage_label": "posts and articles",
            "group": None,
        })
    for cat in CourseCategory.objects.prefetch_related("courses"):
        rows.append({
            "id": cat.id, "kind": LABEL_CATEGORY, "kind_label": "Course category",
            "name": cat.name, "slug": cat.slug,
            "usage_count": cat.courses.count(),
            "usage_label": "courses",
            "group": cat.group,
            "group_label": cat.get_group_display(),
        })
    return rows


def _mark_duplicates(rows):
    """Duplicate detection is a query, not a stored field.

    Two labels look like duplicates when their names match once case and
    surrounding whitespace are ignored, or when their slugs match. Only labels
    of the same kind are ever compared — a blog tag and a course category
    sharing a name are not duplicates, they are two different things.
    """
    by_key = {}
    for row in rows:
        key = (row["kind"], _normalise(row["name"]))
        by_key.setdefault(key, []).append(row)
        slug_key = (row["kind"], "slug:" + (row["slug"] or "").casefold())
        by_key.setdefault(slug_key, []).append(row)

    for group in by_key.values():
        seen = {r["id"]: r for r in group}
        if len(seen) < 2:
            continue
        # The most-used one is the sensible merge target, so it is the one
        # everything else is reported as a duplicate OF.
        ordered = sorted(seen.values(), key=lambda r: (-r["usage_count"], r["id"]))
        keeper = ordered[0]
        for other in ordered[1:]:
            other["duplicate_of"] = {"id": keeper["id"], "name": keeper["name"]}
    return rows


class LabelListView(APIView):
    """GET /api/content/admin/labels/ — tags and categories in one list."""

    permission_classes = [IsStudioEditor]

    def get(self, request):
        rows = _mark_duplicates(_label_rows())

        q = (request.query_params.get("q") or "").strip().casefold()
        if q:
            rows = [r for r in rows if q in r["name"].casefold()]

        rows.sort(key=lambda r: (r["kind"], r["name"].casefold()))
        return Response({
            "results": rows,
            "count": len(rows),
            "duplicate_count": sum(1 for r in rows if r.get("duplicate_of")),
        })

    def post(self, request):
        """Create a label of either kind.

        Closes the last thing `Tags.jsx` / `Categories.jsx` could still do that
        this screen could not, which is what keeps those two screens alive.
        """
        from courses.models import CourseCategory

        from .models import ContentTag

        kind = request.data.get("kind")
        name = (request.data.get("name") or "").strip()
        if kind not in (LABEL_TAG, LABEL_CATEGORY):
            return Response(
                {"detail": "kind must be 'tag' or 'category'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not name:
            return Response(
                {"detail": "Give the label a name."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if kind == LABEL_TAG:
            # ContentTag.slug is unique and slugified from the name, so a
            # case/whitespace variant would raise IntegrityError. Say so in
            # words instead of letting a 500 through.
            existing = next(
                (t for t in ContentTag.objects.all()
                 if _normalise(t.name) == _normalise(name)),
                None,
            )
            if existing is not None:
                return Response(
                    {
                        "detail": (
                            f"“{existing.name}” already exists — the same label "
                            "with different capitalisation is the same label."
                        ),
                        "existing_id": existing.id,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            obj = ContentTag.objects.create(name=name)
            payload = {"id": obj.id, "kind": LABEL_TAG, "name": obj.name}
        else:
            group = request.data.get("group")
            valid = {g for g, _ in CourseCategory.GROUP_CHOICES}
            if group not in valid:
                return Response(
                    {"detail": f"group must be one of: {', '.join(sorted(valid))}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            obj = CourseCategory.objects.create(name=name, group=group)
            payload = {
                "id": obj.id, "kind": LABEL_CATEGORY, "name": obj.name,
                "group": obj.group,
            }

        return Response(payload, status=status.HTTP_201_CREATED)


class LabelMergeView(APIView):
    """POST /api/content/admin/labels/merge/ — {from_id, into_id, kind}

    Repoints every relation inside one transaction, then deletes the source.
    Renaming and merging are the only safe operations here; nothing is ever
    left half-pointed.
    """

    permission_classes = [IsStudioEditor]

    @transaction.atomic
    def post(self, request):
        from courses.models import CourseCategory

        from .models import ContentTag

        kind = request.data.get("kind")
        from_id = request.data.get("from_id")
        into_id = request.data.get("into_id")

        if kind not in (LABEL_TAG, LABEL_CATEGORY):
            return Response(
                {"detail": "kind must be 'tag' or 'category'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if from_id is None or into_id is None:
            return Response(
                {"detail": "from_id and into_id are both required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if str(from_id) == str(into_id):
            return Response(
                {"detail": "A label can’t be merged into itself."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        model = ContentTag if kind == LABEL_TAG else CourseCategory
        source = model.objects.filter(pk=from_id).first()
        target = model.objects.filter(pk=into_id).first()
        if source is None or target is None:
            return Response(
                {"detail": "One of those labels no longer exists."},
                status=status.HTTP_404_NOT_FOUND,
            )

        moved = 0
        if kind == LABEL_TAG:
            for post in source.blog_posts.all():
                post.tags.add(target)
                post.tags.remove(source)
                moved += 1
            for affair in source.current_affairs.all():
                affair.tags.add(target)
                affair.tags.remove(source)
                moved += 1
        else:
            # Note: Merging across groups would move a course out of the group its
            # discovery depends on — most sharply for `competitive`, which is
            # what lists the seven exams at all.
            if source.group != target.group:
                return Response(
                    {
                        "detail": (
                            f"“{source.name}” is in {source.get_group_display()} and "
                            f"“{target.name}” is in {target.get_group_display()}. "
                            "Merging across groups would move its courses out of "
                            "the section visitors browse them in."
                        ),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            for course in source.courses.all():
                course.categories.add(target)
                course.categories.remove(source)
                moved += 1

        name = source.name
        source.delete()
        return Response({
            "detail": f"Merged “{name}” into “{target.name}”.",
            "moved": moved,
            "into": {"id": target.id, "name": target.name},
        })


class LabelDetailView(APIView):
    """PATCH (rename) and DELETE one label."""

    permission_classes = [IsStudioEditor]

    def _resolve(self, kind, pk):
        from courses.models import CourseCategory

        from .models import ContentTag

        # Unlike the create and merge views, this one used to accept any string
        # as `kind` and silently treat everything that wasn't "tag" as a
        # category — so /labels/banana/1/ happily renamed a CourseCategory.
        if kind not in (LABEL_TAG, LABEL_CATEGORY):
            return None
        model = ContentTag if kind == LABEL_TAG else CourseCategory
        return model.objects.filter(pk=pk).first()

    def patch(self, request, kind, pk):
        obj = self._resolve(kind, pk)
        if obj is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        name = (request.data.get("name") or "").strip()
        if not name:
            return Response(
                {"detail": "Give the label a name."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The create path already answers a duplicate with a friendly 409; the
        # rename path used to let the UNIQUE constraint surface as a 500.
        # Checked only where the column really is unique — `ContentTag.name` is,
        # `CourseCategory.name` is not (its save() appends "-2" instead).
        if type(obj)._meta.get_field("name").unique:
            clash = (
                type(obj).objects
                .filter(name__iexact=name).exclude(pk=obj.pk).first()
            )
            if clash is not None:
                return Response(
                    {
                        "detail": (
                            f"“{clash.name}” already exists. Rename this one "
                            "something else, or merge the two labels."
                        ),
                        "existing": {"id": clash.id, "name": clash.name},
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        obj.name = name
        obj.save()
        return Response({"id": obj.id, "name": obj.name, "slug": obj.slug})

    def delete(self, request, kind, pk):
        obj = self._resolve(kind, pk)
        if obj is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        if kind == LABEL_CATEGORY:
            from courses.models import CourseCategory

            used = obj.courses.count()
            last_in_group = (
                CourseCategory.objects.filter(group=obj.group).count() == 1
            )
            # Deleting the last competitive category doesn't just orphan its
            # courses — it removes the group that makes them discoverable.
            if last_in_group and used:
                return Response(
                    {
                        "detail": (
                            f"“{obj.name}” is the only category in "
                            f"{obj.get_group_display()}, and "
                            + (
                                "1 course relies on it. Deleting it would "
                                "remove it from the site’s browsing."
                                if used == 1 else
                                f"{used} courses rely on it. Deleting it "
                                "would remove them from the site’s browsing."
                            )
                        ),
                        "used_by": used,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
        else:
            used = _tag_usage(obj)

        if used:
            return Response(
                {
                    "detail": (
                        f"“{obj.name}” is still used {used} time"
                        f"{'' if used == 1 else 's'}. Merge it into another "
                        "label instead, so nothing loses its label."
                    ),
                    "used_by": used,
                },
                status=status.HTTP_409_CONFLICT,
            )

        name = obj.name
        obj.delete()
        return Response({"detail": f"Deleted “{name}”."})


# ── Publish checklist ─────────────────────────────────────────────
# Levels: "block" cannot be published past, "warn" publishes behind a confirm,
# "ok" is informational. Every check is phrased as what a reader would notice,
# not as a field constraint — "The heading is empty, so this section has no
# title on the page" rather than "heading: required".
HEADING_MIN, HEADING_MAX = 12, 70


def _checklist_for_block(block, draft_payload):
    """Run the checks against the DRAFT view of a section, not the live row.

    Checking the live row would pass a section whose pending edit empties the
    heading, which is exactly the mistake the checklist exists to catch.
    """
    def value(field):
        if draft_payload and field in draft_payload:
            return draft_payload[field]
        return getattr(block, field, "") or ""

    checks = []
    display = {**(block.display_settings or {}), **(value("display_settings") or {})}
    heading = str(value("heading")).strip()
    using_default_heading = display.get("heading") == "default"
    if using_default_heading:
        heading = "Default section heading"
    # The length checks measure what a visitor actually reads, which is both
    # halves. Measuring `heading` alone called the seeded "Explore our" (11
    # chars) "very short" while the rendered line was "Explore our popular
    # courses" (27). Emptiness still keys on `heading` — a section carrying
    # only a second half has no heading to lead with.
    secondary = "" if display.get("heading_secondary") == "hidden" else str(value("heading_secondary")).strip()
    rendered = f"{heading} {secondary}".strip() if secondary else heading
    if not heading:
        checks.append({
            "id": "heading", "level": "block",
            "label": "This section has no heading",
            "note": "Visitors would see the section with no title on it.",
        })
    elif len(rendered) > HEADING_MAX:
        checks.append({
            "id": "heading", "level": "warn",
            "label": "The heading is quite long",
            "note": f"{len(rendered)} characters. Long headings wrap awkwardly on a phone.",
        })
    elif len(rendered) < HEADING_MIN:
        checks.append({
            "id": "heading", "level": "warn",
            "label": "The heading is very short",
            "note": f"{len(rendered)} characters.",
        })
    else:
        checks.append({
            "id": "heading", "level": "ok",
            "label": "The heading reads well", "note": "",
        })

    # A button with words but nowhere to go is the single most common way a
    # homepage edit ships broken, so it blocks rather than warns.
    for which, label_field, href_field in (
        ("main", "cta_primary_label", "cta_primary_href"),
        ("second", "cta_secondary_label", "cta_secondary_href"),
    ):
        if block.section == "courses_hero" or display.get(label_field.rsplit("_", 1)[0]) in ("default", "hidden"):
            continue
        text = str(value(label_field)).strip()
        href = str(value(href_field)).strip()
        if text and not href:
            checks.append({
                "id": f"cta_{which}", "level": "block",
                "label": f"The {which} button has no destination",
                "note": f"“{text}” would do nothing when clicked.",
            })
        elif href and not text:
            checks.append({
                "id": f"cta_{which}", "level": "warn",
                "label": f"The {which} button has a destination but no words",
                "note": "It will not appear on the page.",
            })

    has_picture = bool(value("image") or str(value("image_url")).strip())
    if has_picture:
        checks.append({
            "id": "picture", "level": "ok",
            "label": "The picture is set", "note": "",
        })

    if block.status != PublishStatus.PUBLISHED:
        checks.append({
            "id": "visibility", "level": "warn",
            "label": "This section is hidden from visitors",
            "note": "Publishing saves your changes but the section still won’t show.",
        })

    return checks


class PageChecklistView(APIView):
    """GET /api/content/admin/pages/<key>/checklist/

    Everything the Publish button needs to decide whether it can be pressed.
    Runs over this author's draft, section by section.
    """

    permission_classes = [IsStudioEditor]

    def get(self, request, key):
        page = _page_or_404(key)
        model = page["model"]
        ct = ContentType.objects.get_for_model(model)
        blocks = {b.section: b for b in model.objects.all()}
        drafts = {
            d.object_id: d.payload for d in ContentDraft.objects.filter(
                content_type=ct,
                object_id__in=[b.id for b in blocks.values()],
                author=request.user,
            )
        }

        sections, blocking, warning = [], 0, 0
        for value_, label in page["sections"].choices:
            block = blocks.get(value_)
            if block is None:
                continue
            payload = drafts.get(block.id)
            # Only check sections the author has actually touched — otherwise
            # a pre-existing problem elsewhere on the page blocks an unrelated
            # edit, and the button can never be pressed.
            if not payload:
                continue
            checks = _checklist_for_block(block, payload)
            blocking += sum(1 for c in checks if c["level"] == "block")
            warning += sum(1 for c in checks if c["level"] == "warn")
            sections.append({"key": value_, "label": label, "checks": checks})

        return Response({
            "sections": sections,
            "blocking": blocking,
            "warnings": warning,
            "can_publish": blocking == 0 and bool(sections),
            "nothing_to_publish": not sections,
        })


class LinkTargetsView(APIView):
    """GET /api/content/admin/link-targets/

    Real destinations for a button, so the editor offers a dropdown of pages
    instead of a URL box nobody can fill in correctly. A hand-typed href is
    how a homepage button ends up pointing at a 404.
    """

    permission_classes = [IsStudioEditor]

    def get(self, request):
        groups = [{
            "label": "Site pages",
            "options": [
                {"value": "/", "label": "Home"},
                {"value": "/courses", "label": "All courses"},
                {"value": "/about", "label": "About"},
                {"value": "/contact", "label": "Contact"},
                {"value": "/blogs", "label": "Blog"},
                {"value": "/live", "label": "Live sessions"},
            ],
        }]

        try:
            from courses.models import CourseCategory
            cats = [
                {"value": f"/courses?category={c.slug}", "label": c.name}
                for c in CourseCategory.objects.filter(is_active=True)[:40]
            ]
            if cats:
                groups.append({"label": "Course categories", "options": cats})
        except Exception:  # noqa: BLE001 — a missing catalog must not break the editor
            pass

        return Response({"groups": groups})


# ── Media library ─────────────────────────────────────────────────

class MediaListView(APIView):
    """GET/POST /api/content/admin/media/ — the Pictures screen.

    The list carries ``usage_count`` and ``used_in[]``, which is the whole
    point of the screen: before this, nobody could tell where a picture was
    used, or whether deleting it would blank a live page.

    Note: This does NOT replace ``admin/editor-images``. That route still resolves
    and the blog block editor still uploads through it — they are two views
    over one ``ContentImage`` table, not two libraries.
    """

    permission_classes = [IsStudioEditor]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        from .media import usage_payload
        from .models import ContentImage

        # `usages__target` prefetches the GenericForeignKey too. Without it
        # usage_payload's `usage.target` was one query per usage, and its
        # `.select_related("content_type")` built a fresh queryset that ignored
        # the prefetch cache entirely — a strict +2 queries per asset, ~403 on a
        # full page of the library.
        qs = ContentImage.objects.all().prefetch_related(
            "usages__content_type", "usages__target"
        ).order_by("-created_at")

        q = (request.query_params.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(original_name__icontains=q) | Q(title__icontains=q)
                | Q(alt_text__icontains=q) | Q(file__icontains=q)
            )

        # `count` used to be len(results) after a hard qs[:200] slice, so the
        # library presented itself as complete at exactly 200 and everything
        # past that was unreachable and undeletable through the UI.
        total = qs.count()

        def _int(name, default, cap):
            try:
                return max(1, min(int(request.query_params.get(name) or default), cap))
            except (TypeError, ValueError):
                return default

        page_size = _int("page_size", 60, 200)
        page = _int("page", 1, 10_000)
        start = (page - 1) * page_size

        assets = []
        for asset in qs[start:start + page_size]:
            used_in = usage_payload(asset)
            assets.append({
                "id": asset.id,
                "url": asset.file.url if asset.file else "",
                "name": asset.original_name or (
                    asset.file.name.rsplit("/", 1)[-1] if asset.file else ""
                ),
                "alt_text": asset.alt_text,
                "width": asset.width,
                "height": asset.height,
                "created_at": asset.created_at,
                "usage_count": len(used_in),
                "used_in": used_in,
            })
        return Response({
            "results": assets,
            "count": total,
            "page": page,
            "page_size": page_size,
            "has_more": start + len(assets) < total,
        })

    def post(self, request):
        from .models import ContentImage

        upload = request.FILES.get("file")
        if not upload:
            return Response(
                {"detail": "Choose a picture to upload."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        asset = ContentImage(
            file=upload,
            original_name=(getattr(upload, "name", "") or "")[:200],
            alt_text=request.data.get("alt_text", "") or "",
            uploaded_by=request.user if request.user.is_authenticated else None,
        )
        try:
            asset.full_clean(exclude=["uploaded_by"])
        except DjangoValidationError as exc:
            return Response(
                {"detail": "; ".join(sum(exc.message_dict.values(), []))},
                status=status.HTTP_400_BAD_REQUEST,
            )
        asset.save()
        return Response(
            {
                "id": asset.id,
                "url": asset.file.url,
                "name": asset.original_name,
                "width": asset.width,
                "height": asset.height,
                "usage_count": 0,
                "used_in": [],
            },
            status=status.HTTP_201_CREATED,
        )


class MediaDetailView(APIView):
    """DELETE /api/content/admin/media/<id>/ — refused while in use.

    409 with ``used_in[]`` rather than a bare error, so the screen can name the
    pages that would break and offer to open the first one.
    """

    permission_classes = [IsStudioEditor]

    def delete(self, request, pk):
        from .media import usage_payload
        from .models import ContentImage

        asset = get_object_or_404(ContentImage, pk=pk)
        used_in = usage_payload(asset)
        if used_in:
            where = used_in[0]["title"]
            more = len(used_in) - 1
            return Response(
                {
                    "detail": (
                        f"This picture is still used on “{where}”"
                        + (f" and {more} other place{'' if more == 1 else 's'}" if more else "")
                        + ". Remove it there first."
                    ),
                    "used_in": used_in,
                },
                status=status.HTTP_409_CONFLICT,
            )
        asset.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# ── History ───────────────────────────────────────────────────────

class ActivityFeedView(APIView):
    """GET /api/content/admin/activity/ — the History screen's feed.

    Grouped by day, because that is how the screen renders it; doing the
    grouping here keeps the client from having to re-derive local dates from
    timestamps and getting the boundaries wrong.
    """

    permission_classes = [IsStudioEditor]

    def get(self, request):
        try:
            limit = min(int(request.query_params.get("limit", 50)), 200)
        except (TypeError, ValueError):
            limit = 50

        revisions = (
            ContentRevision.objects
            .select_related("content_type", "actor")
            .all()[:limit]
        )

        groups, order = {}, []
        for rev in revisions:
            local = timezone.localtime(rev.created_at)
            day = local.date().isoformat()
            if day not in groups:
                groups[day] = []
                order.append(day)
            groups[day].append({
                "id": rev.id,
                "action": rev.action,
                "note": rev.note,
                "kind": rev.content_type.model,
                "kind_label": rev.content_type.name,
                "object_id": rev.object_id,
                "actor": (
                    rev.actor.get_full_name() or rev.actor.email
                ) if rev.actor else None,
                "actor_id": rev.actor_id,
                "at": rev.created_at,
                # The feed offers Undo on every row; restoring a snapshot of a
                # row that has since been deleted is a no-op, so say so here
                # rather than letting the click fail.
                "can_restore": bool(rev.snapshot),
            })

        return Response({
            "days": [{"date": d, "items": groups[d]} for d in order],
            "count": len(revisions),
        })


class RevisionRestoreView(APIView):
    """POST /api/content/admin/revisions/<id>/restore/ — the feed's Undo.

    Restoring records a further revision rather than deleting one, so undo of
    an undo works and history is never destroyed.
    """

    permission_classes = [IsStudioEditor]

    def post(self, request, pk):
        revision = get_object_or_404(ContentRevision, pk=pk)
        obj = restore_revision(revision, actor=request.user)
        if obj is None:
            return Response(
                {"detail": "The item this change belonged to no longer exists."},
                status=status.HTTP_410_GONE,
            )
        return Response({
            "detail": "Restored.",
            "object_id": obj.pk,
            "kind": revision.content_type.model,
        })


# ── Drafts ────────────────────────────────────────────────────────

class PageDraftView(APIView):
    """GET/PUT /api/content/admin/pages/<key>/draft/

    The draft is per author. Two editors on the homepage keep separate pending
    changes instead of silently overwriting one another.
    """

    permission_classes = [IsStudioEditor]

    def _blocks(self, page):
        return {b.section: b for b in page["model"].objects.all()}

    def _drafts(self, page, user):
        ct = ContentType.objects.get_for_model(page["model"])
        rows = ContentDraft.objects.filter(
            content_type=ct,
            object_id__in=page["model"].objects.values_list("id", flat=True),
            author=user,
        )
        by_object = {d.object_id: d for d in rows}
        return ct, by_object

    def get(self, request, key):
        page = _page_or_404(key)
        blocks = self._blocks(page)
        _, drafts = self._drafts(page, request.user)
        order = {
            o.section: o for o in HomeSectionOrder.objects.all()
        } if page["model"] is HomeContentBlock else {}

        # Once, not once per section — it instantiates a serializer, and the
        # loop below runs for all 17 sections on every request.
        editable = sorted(_editable_fields(page["model"]))
        sections, payload, changed = [], {}, 0
        for value, label in page["sections"].choices:
            block = blocks.get(value)
            draft = drafts.get(block.id) if block else None
            dirty = sorted((draft.payload or {}).keys()) if draft else []
            changed += len(dirty)
            if dirty:
                payload[value] = draft.payload
            o = order.get(value)
            # The live field values, so the editor can show what is currently
            # on the page under any pending edit. Without these the fields
            # column has nothing to render and every input looks empty.
            values = {}
            if block is not None:
                for name in editable:
                    raw = getattr(block, name, "")
                    # dict/list pass through intact. Flattening them to "" meant
                    # a client that round-tripped what it was handed wrote a
                    # string into `extra`, a JSONField(default=dict).
                    if raw is None:
                        values[name] = ""
                    elif isinstance(raw, (str, int, bool, dict, list)):
                        values[name] = raw
                    else:
                        values[name] = raw.name if hasattr(raw, "name") else ""
                values["img"] = block.image.url if block.image else (
                    block.image_url or ""
                )

            sections.append({
                "key": value,
                "label": label,
                "has_content": block is not None,
                # So the editor can delete a section's copy outright — the last
                # thing the legacy Homepage Content tab could do that this one
                # couldn't. Distinct from hiding: this removes the row, and the
                # public site falls back to its own default copy.
                "block_id": block.id if block else None,
                "status": block.status if block else None,
                "values": values,
                # Drives the section list's amber edited-dot. Derived from the
                # draft's keys, never stored as a flag.
                "edited_fields": dirty,
                "order": o.order if o else None,
                "is_visible": o.is_visible if o else True,
                # The HomeSectionOrder row's id, so the editor can toggle
                # is_visible. Without it the editor could only *display* the
                # hidden state (an eye icon) and not change it, which is what
                # kept the legacy Homepage Content tab alive. Note this is a
                # different kind of hiding from the block's own `status`:
                # is_visible drops the section from the homepage sequence,
                # status is the content's publish state.
                "order_id": o.id if o else None,
                # Whether the public component for this section actually
                # renders HomeListItem rows. The editor offered the list panel
                # on every section, so rows saved against a section that
                # ignores them were invisible on the site forever.
                "supports_list_items": value in SECTIONS_WITH_LIST_ITEMS,
                # …and where that content really lives, for the two sections
                # whose repeatable content is a different model on another
                # screen (cards from courses, questions from answers).
                "list_source": LIST_CONTENT_ELSEWHERE.get(value),
                # The decorative badges pinned to this section, if it has any.
                # Sent as the slot list rather than a boolean so the editor
                # doesn't keep its own copy of the backend's slot table — a
                # slot maps 1:1 to a pre-tested CSS position on the public
                # site, so an invented one would render nowhere.
                "floater_slots": HomeFloater.SLOT_CHOICES_BY_SECTION.get(value, []),
                # Only Featured Courses caps how many showcase cards render.
                "has_card_cap": value == SECTION_WITH_CARD_CAP,
            })

        return Response({
            "page": {"key": key, "label": page["label"], "url": page["url"]},
            # Sorted the way visitors actually see the page, not in enum
            # declaration order. The section list's own footnote promises
            # "the order here is the order visitors see", and it has to be
            # true before drag-to-reorder can mean anything. Sections with no
            # HomeSectionOrder row have no place on the page yet, so they sort
            # last, keeping their declaration order among themselves.
            "sections": sorted(
                sections,
                key=lambda s: (s["order"] is None, s["order"] or 0),
            ),
            "draft": payload,
            "change_count": changed,
        })

    @transaction.atomic
    def put(self, request, key):
        page = _page_or_404(key)
        blocks = self._blocks(page)
        ct = ContentType.objects.get_for_model(page["model"])
        allowed = _editable_fields(page["model"])

        incoming = request.data.get("sections")
        if not isinstance(incoming, dict):
            return Response(
                {"detail": "Expected an object under 'sections'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rejected, saved = {}, 0
        for section_key, fields in incoming.items():
            block = blocks.get(section_key)
            if block is None:
                rejected[section_key] = "no content block for this section"
                continue
            if not isinstance(fields, dict):
                rejected[section_key] = "expected an object of field values"
                continue

            clean = {k: v for k, v in fields.items() if k in allowed}
            bad = sorted(set(fields) - allowed)
            if bad:
                rejected[section_key] = f"not editable: {', '.join(bad)}"

            # Refuse a value the column could never hold, here rather than at
            # publish — the editor is still looking at the field they broke.
            invalid = _field_errors(block, clean)
            if invalid:
                detail = "; ".join(f"{k}: {v}" for k, v in sorted(invalid.items()))
                rejected[section_key] = (
                    f"{rejected[section_key]}; {detail}"
                    if section_key in rejected else detail
                )
                clean = {k: v for k, v in clean.items() if k not in invalid}

            draft, _ = ContentDraft.objects.get_or_create(
                content_type=ct, object_id=block.id, author=request.user,
                defaults={"payload": {}},
            )
            merged = dict(draft.payload or {})
            merged.update(clean)
            # A field edited back to the live value stops being an edit —
            # otherwise the "unpublished edits" count never returns to zero.
            live = snapshot_of(block)
            merged = {
                k: v for k, v in merged.items()
                if k not in live or live[k] != v
            }
            if merged:
                draft.payload = merged
                draft.save(update_fields=["payload", "updated_at"])
                saved += len(merged)
            else:
                draft.delete()

        body = self.get(request, key).data
        body["saved_fields"] = saved
        if rejected:
            body["rejected"] = rejected
        return Response(body)

    @transaction.atomic
    def delete(self, request, key):
        """Discard this author's pending edits for the page."""
        page = _page_or_404(key)
        ct = ContentType.objects.get_for_model(page["model"])
        deleted, _ = ContentDraft.objects.filter(
            content_type=ct,
            object_id__in=page["model"].objects.values_list("id", flat=True),
            author=request.user,
        ).delete()
        return Response({"detail": "Pending edits discarded.", "deleted": deleted})


class PagePublishView(APIView):
    """POST /api/content/admin/pages/<key>/publish/

    Applies this author's drafts onto the live rows inside one transaction and
    deletes them. The payload holds only changed fields, so a field someone
    else edited meanwhile survives instead of being reverted by a stale copy.
    """

    permission_classes = [IsStudioEditor]

    @transaction.atomic
    def post(self, request, key):
        page = _page_or_404(key)
        ct = ContentType.objects.get_for_model(page["model"])
        blocks = {b.id: b for b in page["model"].objects.all()}
        drafts = list(
            ContentDraft.objects
            .select_for_update()
            .filter(content_type=ct, object_id__in=blocks.keys(), author=request.user)
        )

        if not drafts:
            return Response(
                {"detail": "There are no unpublished edits to publish."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Run the checklist before touching anything. A blocking failure means
        # publishing would put something visibly broken on the live site, so
        # the write never starts — the transaction is not the safety net here,
        # refusing is.
        blocking = []
        for draft in drafts:
            block = blocks.get(draft.object_id)
            if block is None:
                continue
            for check in _checklist_for_block(block, draft.payload):
                if check["level"] == "block":
                    blocking.append({**check, "section": block.section})
        if blocking:
            return Response(
                {
                    "detail": (
                        "This can’t go live yet — "
                        + blocking[0]["label"].lower() + "."
                    ),
                    "blocking": blocking,
                },
                status=status.HTTP_409_CONFLICT,
            )

        allowed = _editable_fields(page["model"])
        published = []
        for draft in drafts:
            block = blocks.get(draft.object_id)
            if block is None:
                draft.delete()
                continue

            before = snapshot_of(block)
            payload = {
                field: value for field, value in (draft.payload or {}).items()
                if field in allowed
            }

            invalid = _field_errors(block, payload)
            if invalid:
                first = sorted(invalid)[0]
                return Response(
                    {
                        "detail": (
                            "This can’t go live yet — "
                            f"“{block.get_section_display()}” has a value that "
                            f"won’t fit ({first}). Fix it and publish again."
                        ),
                        "invalid": {block.section: invalid},
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            applied = []
            for field, value in payload.items():
                if field == "display_settings":
                    value = {**(block.display_settings or {}), **value}
                setattr(block, field, value)
                applied.append(field)

            if not applied:
                draft.delete()
                continue

            # A drafted `status` is the editor's explicit show/hide choice, so
            # it wins. Only default to PUBLISHED when they didn't say one way or
            # the other: the checklist promises that publishing a hidden section
            # "still won't show", and force-setting PUBLISHED here broke that
            # promise — a typo fix on a deliberately-archived section silently
            # pushed it onto the live homepage.
            if "status" in applied:
                pass  # the editor said explicitly; their choice wins
            elif block.status != PublishStatus.ARCHIVED:
                block.status = PublishStatus.PUBLISHED
                applied.append("status")

            # Only the columns this publish actually touched. A full-row UPDATE
            # writes back every field from a snapshot read before the
            # transaction started, reverting a concurrent author's edit to a
            # field this draft never mentioned — which is exactly what the
            # class docstring above promises cannot happen.
            written = set(applied)
            if any(f.name == "updated_at" for f in block._meta.fields):
                written.add("updated_at")
            block.save(update_fields=sorted(written))
            record_revision(
                block,
                ContentRevision.ACTION_PUBLISHED,
                actor=request.user,
                note=f"Published {len(applied)} change{'' if len(applied) == 1 else 's'}",
                snapshot=before,
            )
            published.append({"section": block.section, "fields": sorted(applied)})
            draft.delete()

        return Response({
            "detail": "Published.",
            "published": published,
            "section_count": len(published),
        })


# ─────────────────────────────────────────────────────────────────────
# Navbar mega-menu curation (courses.NavMenuLink)
#
# Note: Replace, per column. A group with no active rows keeps the derived
# menu; one row and the admin owns that column. See the model docstring.
# ─────────────────────────────────────────────────────────────────────

NAV_GROUPS = ("school", "competitive", "skill")


def _nav_row(link):
    course = link.course if link.course_id else None
    return {
        "id": link.id,
        "group": link.group,
        "heading": link.heading,
        "label": link.label,
        "course": course.id if course else None,
        "course_title": course.title if course else "",
        "course_status": course.status if course else "",
        "href": link.href,
        "soon": link.soon,
        "order": link.order,
        "is_active": link.is_active,
        "resolved_href": link.resolved_href,
    }


def _derived_nav_preview():
    """What the catalogue derives, ignoring curation entirely.

    Called so the editor can show "here is what visitors see today" and
    offer to start from it, rather than presenting an empty column whose
    only options are "leave alone" or "invent from scratch".

    Note: Must call `derive_nav_categories()` directly, NOT read the public
    endpoint's response. Once a column is curated, the public response's
    `tabs`/`sections` key holds the CURATED content, not the derived
    content — reading it back here would show an admin their own curation
    reflected as if it were "what curation dropped," which defeats the one
    reason this preview exists.
    """
    from courses.views import derive_nav_categories

    tabs, competitive_links = derive_nav_categories()
    return {
        "school": [
            {"heading": t.get("heading") or t.get("label") or "",
             "links": t.get("links", [])}
            for t in tabs
        ],
        "competitive": [
            {"heading": "Competitive Exams", "links": competitive_links},
        ],
        # "skill" has no derived form — deliberately absent.
    }


def _nav_href_from_derived(link):
    """Flatten a derived link's router `state` into a query string.

    The board rows all point at "/courses" and differ only by react-router
    state, which a stored href can't carry. /courses reads the SAME filters
    from `?group=`/`?board=` (Courses.jsx:82-85), so adopting them this way
    keeps every row pointing where it used to instead of collapsing a whole
    board tab onto one undifferentiated /courses link.
    """
    to = link.get("to") or ""
    state = link.get("state") or {}
    params = []
    if state.get("selectedBoardGroup"):
        params.append(("group", state["selectedBoardGroup"]))
    if state.get("selectedBoard"):
        params.append(("board", state["selectedBoard"]))
    if state.get("openCourseId"):
        params.append(("open", str(state["openCourseId"])))
    if state.get("searchQuery"):
        params.append(("q", state["searchQuery"]))
    if to and params:
        return f"{to}?{urlencode(params)}"
    return to


class NavMenuListView(APIView):
    """GET the curated rows (+ what's derived today); POST a new row."""

    permission_classes = [IsStudioEditor]

    def get(self, request):
        from courses.models import Course, NavMenuLink

        links = (
            NavMenuLink.objects.select_related("course")
            .order_by("group", "order", "id")
        )
        rows = {g: [] for g in NAV_GROUPS}
        for link in links:
            rows.setdefault(link.group, []).append(_nav_row(link))

        derived = _derived_nav_preview()
        groups = []
        for key, label in NavMenuLink.GROUP_CHOICES:
            mine = rows.get(key, [])
            groups.append({
                "key": key,
                "label": label,
                "rows": mine,
                # Curated only counts ACTIVE rows — the public endpoint's rule.
                # Deactivating every row hands the column back to the catalogue,
                # which is worth saying out loud in the UI.
                "curated": any(r["is_active"] for r in mine),
                "derived": derived.get(key, []),
            })

        courses = [
            {"id": c.id, "title": c.title, "slug": c.slug, "status": c.status}
            for c in Course.objects.order_by("title").only(
                "id", "title", "slug", "status",
            )
        ]
        return Response({"groups": groups, "courses": courses})

    def post(self, request):
        from courses.models import NavMenuLink

        data = request.data
        group = data.get("group")
        if group not in NAV_GROUPS:
            return Response(
                {"detail": "Unknown menu column."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        link = NavMenuLink(
            group=group,
            heading=(data.get("heading") or "").strip(),
            label=(data.get("label") or "").strip(),
            href=(data.get("href") or "").strip(),
            soon=bool(data.get("soon")),
            is_active=data.get("is_active", True),
        )
        course_id = data.get("course")
        if course_id:
            link.course_id = course_id
        if not link.label:
            return Response(
                {"label": ["Give the link a name — it's what visitors read."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Append to the end of its column so a new row never displaces one.
        last = (
            NavMenuLink.objects.filter(group=group)
            .order_by("-order").values_list("order", flat=True).first()
        )
        link.order = (last or 0) + 1
        try:
            link.full_clean(exclude=["order"])
        except DjangoValidationError as exc:
            return Response(exc.message_dict, status=status.HTTP_400_BAD_REQUEST)
        link.save()
        return Response(_nav_row(link), status=status.HTTP_201_CREATED)


class NavMenuDetailView(APIView):
    """PATCH or DELETE one curated row."""

    permission_classes = [IsStudioEditor]

    def _get(self, pk):
        from courses.models import NavMenuLink

        return NavMenuLink.objects.select_related("course").filter(pk=pk).first()

    def patch(self, request, pk):
        link = self._get(pk)
        if link is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        data = request.data
        for field in ("heading", "label", "href"):
            if field in data:
                setattr(link, field, (data.get(field) or "").strip())
        for field in ("soon", "is_active"):
            if field in data:
                setattr(link, field, bool(data[field]))
        if "course" in data:
            link.course_id = data["course"] or None
        try:
            link.full_clean(exclude=["order"])
        except DjangoValidationError as exc:
            return Response(exc.message_dict, status=status.HTTP_400_BAD_REQUEST)
        link.save()
        return Response(_nav_row(link))

    def delete(self, request, pk):
        link = self._get(pk)
        if link is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        link.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class NavMenuReorderView(APIView):
    """POST {group, ids: [...]} — the complete ordered set for one column.

    Partial lists are refused for the same reason `home-section-order`
    refuses them: a stale tab must not be able to drop a link off the menu.
    """

    permission_classes = [IsStudioEditor]

    @transaction.atomic
    def post(self, request):
        from courses.models import NavMenuLink

        group = request.data.get("group")
        ids = request.data.get("ids")
        if group not in NAV_GROUPS or not isinstance(ids, list):
            return Response(
                {"detail": "group and ids[] are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        existing = list(
            NavMenuLink.objects.filter(group=group).values_list("id", flat=True)
        )
        if sorted(int(i) for i in ids) != sorted(existing):
            return Response(
                {"detail": "Send every link in this column, in order — the "
                           "list looks out of date. Reload and try again."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        for index, pk in enumerate(ids):
            NavMenuLink.objects.filter(pk=pk).update(order=index + 1)
        return Response({"detail": "Order saved."})


class NavMenuAdoptView(APIView):
    """POST {group} — copy today's derived menu into editable rows.

    Curation replaces the whole column, so starting from a blank slate would
    mean retyping a menu that is already correct. This makes the first edit
    a small one.
    """

    permission_classes = [IsStudioEditor]

    @transaction.atomic
    def post(self, request):
        from courses.models import Course, NavMenuLink

        group = request.data.get("group")
        if group not in NAV_GROUPS:
            return Response(
                {"detail": "Unknown menu column."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if NavMenuLink.objects.filter(group=group).exists():
            return Response(
                {"detail": "This column already has links — adopting would "
                           "duplicate them."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        sections = _derived_nav_preview().get(group) or []
        if not sections:
            return Response(
                {"detail": "There's nothing to copy — this column has no "
                           "menu of its own yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Resolve /courses/<slug> back to the FK so an adopted row survives a
        # rename, which is the whole reason the FK is preferred.
        by_slug = {c.slug: c for c in Course.objects.only("id", "slug")}
        created, order = [], 0
        for section in sections:
            for link in section.get("links", []):
                order += 1
                to = _nav_href_from_derived(link)
                course = None
                if to.startswith("/courses/"):
                    course = by_slug.get(to[len("/courses/"):])
                row = NavMenuLink(
                    group=group,
                    heading=section.get("heading") or "",
                    label=link.get("label") or "Untitled",
                    course=course,
                    href="" if (course or link.get("soon")) else to,
                    soon=bool(link.get("soon")) or not (course or to),
                    order=order,
                )
                row.save()
                created.append(_nav_row(row))
        return Response(
            {"detail": f"Copied {len(created)} links you can now edit.",
             "rows": created},
            status=status.HTTP_201_CREATED,
        )
