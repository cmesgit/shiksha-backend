# PLACEMENT: backend/content/views.py
#
# Public, read-only endpoints. The project's DRF default is
# IsAuthenticated (cookie-JWT), so every view here sets AllowAny
# explicitly. Writes happen only through Django admin.
#
# Caching strategy:
#   • List endpoints — cached under a version-keyed cache key
#     (content/cache.py). Any admin edit bumps the version, so caches
#     invalidate instantly; TTL is only a safety net.
#   • Detail endpoints — not cached: single-row unique-index lookups, and
#     blog detail increments view_count.

from django.conf import settings
from django.db.models import F, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .cache import LIST_TTL, list_cache_key
from django.core.cache import cache

from .models import (
    Announcement, BlogPost, ContentTag, CurrentAffair, DemoVideo, FAQItem,
    HomeContentBlock, HomeFloater, HomeListItem, HomeSectionOrder,
    Locale, PublishStatus, ShowcaseCourse, TickerSlot,
)
from .serializers import (
    AnnouncementSerializer, BlogPostDetailSerializer, BlogPostListSerializer,
    CurrentAffairDetailSerializer, CurrentAffairListSerializer,
    DemoVideoSerializer, FAQItemSerializer, HomeContentBlockSerializer,
    HomeFloaterSerializer, HomeListItemSerializer, HomeSectionOrderSerializer,
    ShowcaseCourseSerializer,
)


class ContentPagination(PageNumberPagination):
    page_size = 12
    page_size_query_param = "page_size"
    max_page_size = 50


class CachedListAPIView(generics.ListAPIView):
    """ListAPIView whose full JSON response is memoised per
    (content version, path, query-string)."""

    permission_classes = [AllowAny]
    pagination_class = ContentPagination

    def list(self, request, *args, **kwargs):
        key = list_cache_key(request)
        cached = cache.get(key)
        if cached is not None:
            return Response(cached)
        response = super().list(request, *args, **kwargs)
        cache.set(key, response.data, LIST_TTL)
        return response


# ── Blog ──────────────────────────────────────────────────────────

class BlogPostListView(CachedListAPIView):
    """GET /api/content/blogs/
    Filters: ?class_level=9  ?subject=economics  ?tag=ncert
             ?featured=1     ?q=resources        ?locale=hi (default en)
             &page= &page_size=

    No cross-locale merge/fallback here (that's a detail-page-only concept,
    see BlogPostDetailView) — a `?locale=hi` listing simply returns however
    many Hindi rows exist today; fewer cards than the English list until
    more translations are added is expected, not a bug.
    """

    serializer_class = BlogPostListSerializer

    def get_queryset(self):
        p = self.request.query_params
        qs = (
            BlogPost.objects.published()
            .filter(locale=p.get("locale", Locale.EN))
            .prefetch_related(Prefetch("tags", ContentTag.objects.only("name")))
        )
        if p.get("class_level"):
            qs = qs.filter(class_level=p["class_level"])
        if p.get("subject"):
            qs = qs.filter(subject=p["subject"])
        if p.get("tag"):
            qs = qs.filter(tags__slug=p["tag"])
        if p.get("featured"):
            qs = qs.filter(is_featured=True)
        if p.get("q"):
            q = p["q"].strip()
            qs = qs.filter(
                Q(title__icontains=q)
                | Q(excerpt__icontains=q)
                | Q(slug__icontains=q)
            )
        return qs.distinct().order_by(*self._ordering(p.get("sort")))

    # Whitelisted, because an open `?ordering=` on a public endpoint lets a
    # caller sort by any column including ones the serializer never exposes.
    SORTS = {
        "newest":   ("-publish_at",),
        "oldest":   ("publish_at",),
        "popular":  ("-view_count", "-publish_at"),
        "title":    ("title", "-publish_at"),
    }

    def _ordering(self, sort):
        """Default stays `-publish_at`, which is what Meta.ordering gave and
        what every existing caller already relies on. An unknown value falls
        back to it rather than 400ing — a stale bookmark should not break the
        listing. The secondary key makes the order total: `popular` ties at
        view_count=0 for most rows, and an unstable sort reshuffles the page
        on every request, which paginates badly."""
        return self.SORTS.get((sort or "").strip().lower(), self.SORTS["newest"])


class BlogPostDetailView(generics.RetrieveAPIView):
    """GET /api/content/blogs/<path:slug>/?locale=hi — path-style slugs
    supported. Falls back to the English row for the same slug (never a
    404, never a silent redirect) when the requested locale has no
    translation yet — the response's `is_fallback_locale` flag lets the
    frontend show a "not yet translated" banner while keeping the
    originally-requested URL intact."""

    permission_classes = [AllowAny]
    serializer_class = BlogPostDetailSerializer
    lookup_field = "slug"
    lookup_url_kwarg = "slug"

    def get_queryset(self):
        locale = self.request.query_params.get("locale", Locale.EN)
        return BlogPost.objects.published().filter(locale=locale).select_related("author")

    def retrieve(self, request, *args, **kwargs):
        locale = request.query_params.get("locale", Locale.EN)
        slug = self.kwargs[self.lookup_url_kwarg]
        try:
            instance = self.get_object()
        except Http404:
            if locale == Locale.EN:
                raise
            fallback_qs = (
                BlogPost.objects.published().filter(locale=Locale.EN, slug=slug)
                .select_related("author")
            )
            instance = get_object_or_404(fallback_qs, slug=slug)
            instance.is_fallback_locale = True
        BlogPost.objects.filter(pk=instance.pk).update(
            view_count=F("view_count") + 1
        )
        return Response(self.get_serializer(instance).data)


class BlogPostRelatedView(generics.GenericAPIView):
    """GET /api/content/blogs/<path:slug>/related/?locale=

    An article page had no way out but the Back button: no related posts, no
    next/previous chapter. The data model already supported both cheaply —
    `chapter_number` plus the `(class_level, subject)` index — and nothing
    used it.

    Returns three things, because they answer different questions:

        prev / next — the chapters either side of this one in the SAME
                      class_level + subject. This is the spine of a textbook
                      series and is what a reader working through Class 9
                      Science actually wants.
        related     — up to four more posts from the same class_level +
                      subject, nearest chapter first, excluding prev/next and
                      the post itself.

    `prev`/`next` are null for a post with no `chapter_number` (most
    non-series posts), and `related` degrades to same-subject-any-class
    rather than returning nothing, so the foot of the page is never empty
    for a post that has siblings.
    """

    permission_classes = [AllowAny]

    RELATED_LIMIT = 4

    def get(self, request, slug):
        locale = request.query_params.get("locale", Locale.EN)
        base = BlogPost.objects.published().filter(locale=locale)
        post = get_object_or_404(base, slug=slug)

        siblings = base.filter(
            class_level=post.class_level, subject=post.subject,
        ).exclude(pk=post.pk)

        prev_post = next_post = None
        if post.chapter_number is not None:
            numbered = siblings.filter(chapter_number__isnull=False)
            prev_post = (numbered
                         .filter(chapter_number__lt=post.chapter_number)
                         .order_by("-chapter_number").first())
            next_post = (numbered
                         .filter(chapter_number__gt=post.chapter_number)
                         .order_by("chapter_number").first())

        used = {p.pk for p in (prev_post, next_post) if p}
        related = list(siblings.exclude(pk__in=used)
                       .order_by("chapter_number", "-publish_at")
                       [: self.RELATED_LIMIT])

        # A post that is the only one in its class+subject still deserves a
        # footer. Widen to the same subject across class levels before
        # giving up — a Class 9 chemistry reader is plausibly served by a
        # Class 10 chemistry post, and an empty row is served by nothing.
        if not related:
            related = list(
                base.filter(subject=post.subject)
                .exclude(pk=post.pk).exclude(pk__in=used)
                .order_by("-publish_at")[: self.RELATED_LIMIT]
            )

        ser = BlogPostListSerializer
        ctx = self.get_serializer_context()
        return Response({
            "prev": ser(prev_post, context=ctx).data if prev_post else None,
            "next": ser(next_post, context=ctx).data if next_post else None,
            "related": ser(related, many=True, context=ctx).data,
        })


# ── Current affairs ───────────────────────────────────────────────

class CurrentAffairListView(CachedListAPIView):
    """GET /api/content/current-affairs/
    Filters: ?category=economy ?date=2026-07-01 ?month=2026-07 ?q=
    """

    serializer_class = CurrentAffairListSerializer

    def get_queryset(self):
        qs = CurrentAffair.objects.published().prefetch_related("tags")
        p = self.request.query_params
        if p.get("category"):
            qs = qs.filter(category=p["category"])
        if p.get("date"):
            qs = qs.filter(affair_date=p["date"])
        if p.get("month"):  # YYYY-MM
            try:
                year, month = p["month"].split("-")
                qs = qs.filter(affair_date__year=int(year),
                               affair_date__month=int(month))
            except (ValueError, AttributeError):
                pass
        if p.get("q"):
            q = p["q"].strip()
            qs = qs.filter(Q(title__icontains=q) | Q(summary__icontains=q))
        return qs.distinct()


class CurrentAffairDetailView(generics.RetrieveAPIView):
    permission_classes = [AllowAny]
    serializer_class = CurrentAffairDetailSerializer
    lookup_field = "slug"

    def get_queryset(self):
        return CurrentAffair.objects.published()


# ── FAQ / announcements / showcase ────────────────────────────────

class FAQListView(CachedListAPIView):
    """GET /api/content/faqs/?page_key=home (unpaginated: FAQs are short)."""

    serializer_class = FAQItemSerializer
    pagination_class = None

    def get_queryset(self):
        qs = FAQItem.objects.filter(status=PublishStatus.PUBLISHED)
        page_key = self.request.query_params.get("page_key")
        if page_key:
            qs = qs.filter(page=page_key)
        return qs


class AnnouncementListView(CachedListAPIView):
    """GET /api/content/announcements/[?slot=] — currently-live only.

    `slot` defaults to **navbar**, which is what keeps the existing strip
    working unchanged: the site-wide strip has always called this endpoint
    with no parameters, and must keep getting exactly the rows it always did.
    Every other ticker surface passes its own slot.

    Caching is safe here — `list_cache_key` (content/cache.py:34-37) already
    folds the sorted query string into the key, so `?slot=hero` cannot be
    served a cached navbar response.
    """

    serializer_class = AnnouncementSerializer
    pagination_class = None

    def get_queryset(self):
        slot = self.request.query_params.get("slot") or TickerSlot.NAVBAR
        if slot not in TickerSlot.values:
            # 400 rather than an empty list. A typo'd slot returning [] is
            # indistinguishable from "nothing is scheduled here", which is the
            # same failure mode as admin.js's safe() turning an outage into
            # empty content — the bug that once read as "there is no content".
            raise DRFValidationError({
                "slot": f"Unknown slot '{slot}'. Valid: "
                        f"{', '.join(TickerSlot.values)}.",
            })
        return Announcement.objects.for_slot(slot)


class ShowcaseListView(CachedListAPIView):
    """GET /api/content/showcase/ — homepage featured-course cards."""

    serializer_class = ShowcaseCourseSerializer
    pagination_class = None

    def get_queryset(self):
        return ShowcaseCourse.objects.filter(status=PublishStatus.PUBLISHED)


# ── Homepage content ───────────────────────────────────────────────

class HomeContentListView(CachedListAPIView):
    """GET /api/content/home-content/?section=hero"""

    serializer_class = HomeContentBlockSerializer
    pagination_class = None

    def get_queryset(self):
        qs = HomeContentBlock.objects.filter(status=PublishStatus.PUBLISHED)
        section = self.request.query_params.get("section")
        if section:
            qs = qs.filter(section=section)
        return qs


class HomeListItemListView(CachedListAPIView):
    """GET /api/content/home-list-items/?section=why_shiksha"""

    serializer_class = HomeListItemSerializer
    pagination_class = None

    def get_queryset(self):
        qs = HomeListItem.objects.filter(status=PublishStatus.PUBLISHED)
        p = self.request.query_params
        if p.get("section"):
            qs = qs.filter(section=p["section"])
        if p.get("variant"):
            qs = qs.filter(variant=p["variant"])
        return qs


class HomeFloaterListView(CachedListAPIView):
    """GET /api/content/home-floaters/?section=why_choose"""

    serializer_class = HomeFloaterSerializer
    pagination_class = None

    def get_queryset(self):
        qs = HomeFloater.objects.filter(status=PublishStatus.PUBLISHED)
        section = self.request.query_params.get("section")
        if section:
            qs = qs.filter(section=section)
        return qs


class HomeSectionOrderListView(CachedListAPIView):
    """GET /api/content/home-section-order/ — ordered, visible-only list of
    homepage sections, so the public site can render sections in whatever
    sequence the admin has configured instead of a hardcoded JSX order."""

    serializer_class = HomeSectionOrderSerializer
    pagination_class = None

    def get_queryset(self):
        return HomeSectionOrder.objects.filter(is_visible=True)


class DemoVideoListView(CachedListAPIView):
    """GET /api/content/demo-videos/ — the landing page's walkthrough clips.

    Excludes rows with no ``bunny_video_id``. Published-but-unconfigured is a
    real state (an admin creates the row, then uploads), and a row that reaches
    the frontend without a video renders a play button opening an empty player.
    Filtering here means the site's own "is there anything to show" check is
    just ``list.length``, so before any clip is uploaded the floating button
    does not render at all rather than rendering broken.

    Also excludes rows Bunny has not finished encoding. A guid proves a slot
    was created, not that it holds anything: on 2026-09-11 two uploads returned
    success, stored zero bytes, and stuck at status 2 — so the homepage offered
    two demos that opened an empty player. Requiring ``bunny_status == 4``
    closes the second route to the exact failure the guid check was written to
    prevent. The cost is that a freshly-pasted guid stays invisible until
    ``sync_demo_videos`` runs, which is the safe direction: unknown means
    hidden.
    """

    serializer_class = DemoVideoSerializer
    pagination_class = None

    def get_queryset(self):
        # BUNNY_LIBRARY_ID has no default in settings_base and is None when the
        # environment does not set it, which makes embed_url() None for every
        # row. Serving those would hand the frontend a menu of videos that
        # cannot play. Checked here rather than per-row because it is a
        # process-wide setting: either the whole library is configured or none
        # of it is.
        if not settings.BUNNY_LIBRARY_ID:
            return DemoVideo.objects.none()
        return (
            DemoVideo.objects
            .filter(status=PublishStatus.PUBLISHED,
                    bunny_status=DemoVideo.BUNNY_FINISHED)
            .exclude(bunny_video_id="")
        )


def _public_teacher_name(user):
    """A name safe to show to an anonymous visitor, or None.

    Mirrors courses/admin_academy_views.py's `_teacher_name`, which is
    admin-only and falls back to `user.email`, then `user.username`, as a
    last resort — the email fallback is exactly the PII leak a public feed
    card must not repeat, and the username fallback is exactly what turned
    a real, unremarkable "no display name set yet" account into a public
    card reading "nili020903 joined". A username is an identifier, not a
    name a visitor should be shown as one. A caller gets None when no
    presentable human name exists, and skips the card.
    """
    lp = getattr(user, "default_learner_profile", None)
    lp = lp() if callable(lp) else None
    if lp and getattr(lp, "full_name", ""):
        return lp.full_name
    return (user.get_full_name() or "").strip() or None


# Mirrors courses.management.commands.seed_academy_launch.SEED_EMAIL_DOMAIN.
# Kept as a local copy rather than importing from a management command
# module — those are entry points, not a library surface other code should
# depend on. The academy-launch roster (16 named demo teachers, real
# TeachingAssignment rows, no TeacherProfile/role by design) lives entirely
# on this domain, and this is the only thing that reliably tells them apart
# from a real account: the investigation that led here found a
# TeacherProfile+role gate does NOT separate "real" from "demo" on this
# platform — every real account currently lacks both, and every demo
# account was deliberately built to lack them too. Domain is the one signal
# the seeder cannot accidentally omit.
SEED_EMAIL_DOMAIN = "example.shikshacom.com"


class HomeHeroHighlightsView(APIView):
    """GET /api/content/home/hero-highlights/ — the hero's stat counters and
    "just published" feed (homepage hero v3, floating-stack/orbit design).

    Cached like DirectoryStatsView (skills/directory_views.py): a flat TTL,
    no version-bump invalidation — none of the five source models here
    (User/TeacherProfile, Course, StudyMaterial, Quiz, LiveSession) are wired
    into content/cache.py's bump list, so a signal-based scheme would need
    new signals on four other apps for no real gain over a short TTL on an
    endpoint nobody needs to the second.
    """

    permission_classes = [AllowAny]
    CACHE_KEY = "content:home-hero-highlights:v1"
    CACHE_SECONDS = 1800  # 30 min
    NEW_WINDOW_DAYS = 30
    FEED_LIMIT_PER_TYPE = 4
    # Trims the merged, time-sorted feed to a sensible marquee length. Not a
    # correctness cap — every type already queried at most FEED_LIMIT_PER_TYPE
    # rows, so this can only drop the globally-oldest of those, never hide an
    # entire type.
    FEED_LIMIT_TOTAL = 16

    def get(self, request):
        cached = cache.get(self.CACHE_KEY)
        if cached is not None:
            return Response(cached)
        payload = {"stats": self._stats(), "feed": self._feed()}
        cache.set(self.CACHE_KEY, payload, self.CACHE_SECONDS)
        return Response(payload)

    def _stats(self):
        from courses.models import Course
        from courses.views import PUBLIC_COURSE_STATUSES
        from django.contrib.auth import get_user_model
        from quizzes.models import Quiz
        from quizzes.visibility import visible_quiz_q

        User = get_user_model()
        since = timezone.now() - timezone.timedelta(days=self.NEW_WINDOW_DAYS)

        # Originally gated on an approved TeacherProfile + active TEACHER
        # role, which sounded like the obviously-correct definition of "a
        # real teacher" — until it was checked against prod. Every one of
        # the 16 people actually staffing subjects (real names, 1-24 active
        # assignments each) turned out to be the academy-launch's demo
        # roster, which is deliberately built WITHOUT a profile or role
        # precisely so it stays invisible on real-facing surfaces like the
        # chat directory. Meanwhile the only accounts that DID have a
        # profile+role were two dev/test logins and one real person with no
        # display name. Gating on profile+role was therefore gating on
        # "is this a demo account" by accident, not on "is this a real
        # teacher" — the two happened to be inverses of each other on this
        # platform at the time. The actual ground truth for "is teaching
        # something" is an active TeachingAssignment; the actual ground
        # truth for "is this a demo account" is the seed email domain. Using
        # those two signals directly, rather than profile/role as a proxy
        # for both, is what makes this count both inclusive of real teachers
        # whose profile bookkeeping never got filled in AND still honest
        # about not counting demo content as real activity.
        #
        # ONE filter() call across the multi-valued relation
        # (teaching_assignments), then .distinct() — chaining separate
        # .filter() calls on a multi-valued relation produces independent
        # joins and inflates the count. See courses/admin_academy_views.py's
        # own documented version of this trap.
        teachers_qs = (
            User.objects
            .exclude(email__iendswith=f"@{SEED_EMAIL_DOMAIN}")
            .filter(teaching_assignments__is_active=True)
            .distinct()
        )
        teachers_new = teachers_qs.filter(date_joined__gte=since).count()

        courses_qs = Course.objects.filter(status__in=PUBLIC_COURSE_STATUSES)
        courses_new = courses_qs.filter(created_at__gte=since).count()

        # Exists()-based, not a join — see quizzes/visibility.py's module
        # docstring on why this must never be "simplified" into one.
        # batch_id=None degrades to course-wide-only, which is the correct,
        # fail-closed choice for an anonymous/public count: a batch-scoped
        # quiz is enrolment-gated content, not something a visitor can see.
        quizzes_qs = Quiz.objects.filter(
            visible_quiz_q(None),
            subject__course__status__in=PUBLIC_COURSE_STATUSES,
        )
        quizzes_new = quizzes_qs.filter(created_at__gte=since).count()

        return {
            "teachers": {"label": "Teachers", "total": teachers_qs.count(), "new_count": teachers_new},
            "courses": {"label": "Courses", "total": courses_qs.count(), "new_count": courses_new},
            "quizzes": {"label": "Quizzes", "total": quizzes_qs.count(), "new_count": quizzes_new},
        }

    def _feed(self):
        from courses.models import Course, TeachingAssignment
        from courses.views import PUBLIC_COURSE_STATUSES
        from django.contrib.auth import get_user_model
        from livestream.models import LiveSession
        from materials.models import StudyMaterial
        from quizzes.models import PracticeSet, Quiz
        from quizzes.visibility import visible_quiz_q

        User = get_user_model()
        limit = self.FEED_LIMIT_PER_TYPE
        items = []
        # A low-activity subject can make an 84-day-old row the "most
        # recent" one it has — without this, a seeded example quiz from the
        # academy launch, or a teacher who joined months ago, surfaces in a
        # "just published" feed as if it happened today. Bounding every
        # creation-ordered query to NEW_WINDOW_DAYS means an empty result
        # here is the honest answer (nothing recent), not a stale one
        # dressed up as recent. Live sessions are excluded from this bound —
        # they're already filtered on end_time (is it happening now/soon),
        # which is the right recency notion for a scheduled event, not when
        # the DB row was created.
        since = timezone.now() - timezone.timedelta(days=self.NEW_WINDOW_DAYS)

        # See _stats() for why this counts real (non-seed) teaching accounts
        # by email domain + active assignment, not by profile/role.
        teachers = (
            User.objects
            .exclude(email__iendswith=f"@{SEED_EMAIL_DOMAIN}")
            .filter(teaching_assignments__is_active=True, date_joined__gte=since)
            .distinct()
            .order_by("-date_joined")[:limit]
        )
        for user in teachers:
            name = _public_teacher_name(user)
            if not name:
                continue
            # A teacher's own self-reported subject lived on TeacherProfile,
            # which real accounts here don't reliably have — the subject
            # they're actually assigned to teach is the ground truth anyway.
            assignment = (
                TeachingAssignment.objects
                .filter(teacher=user, is_active=True)
                .select_related("subject")
                .order_by("-assigned_at")
                .first()
            )
            subject = assignment.subject.name if assignment else ""
            profile = getattr(user, "teacher_profile", None)
            years = profile.teaching_experience_years if profile else None
            if subject and years:
                subtitle = f"{subject} · {years} years teaching"
            else:
                subtitle = subject or "New mentor on ShikshaCom"
            items.append({
                "type": "new_teacher",
                "title": f"{name} joined",
                "subtitle": subtitle,
                "timestamp": user.date_joined,
            })

        courses = (
            Course.objects.filter(status__in=PUBLIC_COURSE_STATUSES, created_at__gte=since)
            .select_related("board")
            .order_by("-created_at")[:limit]
        )
        for course in courses:
            bits = []
            if course.board_id:
                bits.append(course.board.name)
            if course.class_level:
                bits.append(f"Class {course.class_level}")
            items.append({
                "type": "new_course",
                "title": course.title,
                "subtitle": " · ".join(bits) or "Now enrolling",
                "timestamp": course.created_at,
                # The one feed type with a real, purpose-built anonymous
                # destination (PublicCourseBySlugView). blank for a course
                # with no slug yet rather than linking to a 404.
                "course_slug": course.slug or None,
            })

        materials = (
            StudyMaterial.objects.filter(
                subject__course__status__in=PUBLIC_COURSE_STATUSES, created_at__gte=since,
            )
            .select_related("subject__course", "chapter")
            .order_by("-created_at")[:limit]
        )
        for material in materials:
            bits = [material.subject.name]
            if material.chapter_id:
                bits.append(material.chapter.title)
            items.append({
                "type": "new_material",
                "title": material.title,
                "subtitle": " · ".join(bits),
                "timestamp": material.created_at,
                # No public page for an individual material exists (nor does
                # the "Guest Preview" the marketing copy advertises — it was
                # never built). The honest destination is the parent course
                # page, not a fabricated material-detail link that 404s.
                "course_slug": material.subject.course.slug or None,
            })

        quizzes = (
            Quiz.objects.filter(
                visible_quiz_q(None),
                subject__course__status__in=PUBLIC_COURSE_STATUSES,
                created_at__gte=since,
            )
            .select_related("subject__course")
            .order_by("-created_at")[:limit]
        )
        quiz_type_items = []
        for quiz in quizzes:
            bits = [quiz.subject.name]
            if quiz.time_limit_minutes:
                bits.append(f"{quiz.time_limit_minutes} min")
            quiz_type_items.append({
                "type": "new_quiz",
                "title": quiz.title,
                "subtitle": " · ".join(bits),
                "timestamp": quiz.created_at,
                # This Quiz (quizzes.models.Quiz) has no anonymous detail
                # page, so this falls back to the parent course, same
                # honesty reasoning as new_material above.
                "course_slug": quiz.subject.course.slug or None,
                "practice_set_slug": None,
            })

        # Public Quiz Hub practice sets (quizzes.models.PracticeSet) are a
        # DISJOINT model from Quiz above — course-less, batch-less, no FK
        # between the two (see PracticeSet's own docstring). They share the
        # "new_quiz" card type because to a visitor both are just "a new
        # quiz appeared"; unlike a Quiz row, a PracticeSet DOES have a real
        # anonymous detail page (the Hub's own `/quiz?set=<slug>` deep link,
        # see QuizHub.jsx), so it gets an honest direct link instead of
        # falling back to a course.
        practice_sets = (
            PracticeSet.objects.filter(
                status=PracticeSet.STATUS_PUBLISHED, created_at__gte=since,
            )
            .select_related("subject_tag")
            .order_by("-created_at")[:limit]
        )
        for practice_set in practice_sets:
            bits = [practice_set.subject_tag.label]
            if practice_set.minutes:
                bits.append(f"{practice_set.minutes} min")
            quiz_type_items.append({
                "type": "new_quiz",
                "title": practice_set.title,
                "subtitle": " · ".join(bits),
                "timestamp": practice_set.created_at,
                "course_slug": None,
                "practice_set_slug": practice_set.slug,
            })

        # Both sources already queried at most `limit` rows each; re-cap the
        # merged, time-sorted result so "new_quiz" still contributes no more
        # than FEED_LIMIT_PER_TYPE cards overall, matching every other type.
        quiz_type_items.sort(key=lambda item: item["timestamp"], reverse=True)
        items.extend(quiz_type_items[:limit])

        now = timezone.now()
        sessions = (
            LiveSession.objects.filter(
                course__status__in=PUBLIC_COURSE_STATUSES,
                status__in=[
                    LiveSession.STATUS_SCHEDULED, LiveSession.STATUS_WAITING,
                    LiveSession.STATUS_LIVE, LiveSession.STATUS_PAUSED,
                    LiveSession.STATUS_RECONNECTING,
                ],
                end_time__gte=now,
            )
            .select_related("subject", "course")
            .order_by("start_time")[:limit]
        )
        for session in sessions:
            live_now = session.computed_status() == LiveSession.STATUS_LIVE
            items.append({
                "type": "live_session",
                "title": session.title,
                "subtitle": f"{session.subject.name} · {'Live now' if live_now else 'Starting soon'}",
                "timestamp": session.start_time,
                # Joining a session is always ProtectedRoute-gated and has no
                # anonymous deep-link; the course page is the honest fallback.
                "course_slug": session.course.slug or None,
            })

        items.sort(key=lambda item: item["timestamp"], reverse=True)
        trimmed = items[: self.FEED_LIMIT_TOTAL]
        for item in trimmed:
            item["timestamp"] = item["timestamp"].isoformat()
        return trimmed
