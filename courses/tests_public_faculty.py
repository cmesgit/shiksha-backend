"""GET /courses/public/faculty/ — the guest-facing teaser faculty list.

Built so the Flutter app's guest Explore screen can show real teachers
instead of omitting the section entirely (no public, unauthenticated
faculty-directory endpoint existed before this). See `PublicFacultyView`'s
own docstring for the privacy reasoning — this view must NEVER expose a
`TeacherProfile` field directly.
"""
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Role, TeacherProfile, User, UserRole

from .models import Course, Subject, TeachingAssignment
from .views import normalize_subject_label

URL = "/api/courses/public/faculty/"


class PublicFacultyViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.teacher_role, _ = Role.objects.get_or_create(name="TEACHER")

    def setUp(self):
        self.client = APIClient()
        # This view caches on the request, and these tests assert on freshly
        # added rows, so a leftover entry from another test would mask
        # everything — same pattern as tests_public_featured.py.
        cache.clear()

    def _teacher(self, username, academy_status=TeacherProfile.TRACK_APPROVED,
                 first_name="", last_name=""):
        user = User.objects.create_user(
            username=username, email=f"{username}@example.com",
            password="whatever-9", first_name=first_name, last_name=last_name,
        )
        UserRole.objects.create(
            user=user, role=self.teacher_role, is_active=True, is_primary=True,
        )
        TeacherProfile.objects.create(user=user, academy_status=academy_status)
        return user

    def _rows(self):
        res = self.client.get(URL)
        self.assertEqual(res.status_code, 200, res.content)
        return res.data

    def test_an_approved_staffed_teacher_appears_with_name_subject_and_range(self):
        teacher = self._teacher("pf_t1", first_name="Lalrina", last_name="")
        course10 = Course.objects.create(title="Class 10 CBSE", class_level=10)
        subj = Subject.objects.create(course=course10, name="Mathematics")
        TeachingAssignment.objects.create(teacher=teacher, subject=subj, is_active=True)

        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Lalrina")
        self.assertEqual(rows[0]["subject_area"], "Mathematics")
        self.assertEqual(rows[0]["class_range"], "Class 10")

    def test_multiple_class_levels_render_as_a_range(self):
        teacher = self._teacher("pf_t2", first_name="Hmingthanzuali")
        c9 = Course.objects.create(title="Class 9 CBSE", class_level=9)
        c12 = Course.objects.create(title="Class 12 CBSE", class_level=12)
        s9 = Subject.objects.create(course=c9, name="English")
        s12 = Subject.objects.create(course=c12, name="English")
        TeachingAssignment.objects.create(teacher=teacher, subject=s9, is_active=True)
        TeachingAssignment.objects.create(teacher=teacher, subject=s12, is_active=True)

        row = self._rows()[0]
        self.assertEqual(row["class_range"], "Class 9 to 12")
        # Two assignments, same subject name — deduplicated, not "English, English".
        self.assertEqual(row["subject_area"], "English")

    def test_important_subject_list_is_capped_at_three(self):
        teacher = self._teacher("pf_t3", first_name="Many Subjects")
        course = Course.objects.create(title="Class 10 CBSE", class_level=10)
        names = ["Biology", "Chemistry", "Geography", "History", "Physics"]
        for n in names:
            s = Subject.objects.create(course=course, name=n)
            TeachingAssignment.objects.create(teacher=teacher, subject=s, is_active=True)

        row = self._rows()[0]
        shown = row["subject_area"].split(", ")
        self.assertEqual(len(shown), 3)
        # Alphabetical, so the cap is deterministic rather than insertion-order.
        self.assertEqual(shown, ["Biology", "Chemistry", "Geography"])

    def test_important_a_pending_teacher_is_refused_even_if_staffed(self):
        teacher = self._teacher(
            "pf_t4", academy_status=TeacherProfile.TRACK_PENDING, first_name="Pending",
        )
        course = Course.objects.create(title="Class 10 CBSE", class_level=10)
        subj = Subject.objects.create(course=course, name="Mathematics")
        TeachingAssignment.objects.create(teacher=teacher, subject=subj, is_active=True)

        self.assertEqual(self._rows(), [])

    def test_an_approved_but_unstaffed_teacher_does_not_appear(self):
        self._teacher("pf_t5", first_name="Unstaffed")
        self.assertEqual(self._rows(), [])

    def test_important_an_inactive_assignment_does_not_count_as_staffed(self):
        teacher = self._teacher("pf_t6", first_name="Inactive")
        course = Course.objects.create(title="Class 10 CBSE", class_level=10)
        subj = Subject.objects.create(course=course, name="Mathematics")
        TeachingAssignment.objects.create(
            teacher=teacher, subject=subj, is_active=False,
        )
        self.assertEqual(self._rows(), [])

    def test_important_a_set_null_assignment_with_no_teacher_is_skipped_not_crashed(self):
        # TeachingAssignment.teacher is SET_NULL and prod genuinely carries
        # active PRIMARY rows with nobody in them (CLAUDE.md's academy-launch
        # notes). A naive teacher_id grouping would KeyError on these.
        course = Course.objects.create(title="Class 10 CBSE", class_level=10)
        subj = Subject.objects.create(course=course, name="Mathematics")
        TeachingAssignment.objects.create(teacher=None, subject=subj, is_active=True)
        self.assertEqual(self._rows(), [])

    def test_important_response_exposes_only_the_three_safe_fields(self):
        teacher = self._teacher("pf_t7", first_name="Safe Fields")
        course = Course.objects.create(title="Class 10 CBSE", class_level=10)
        subj = Subject.objects.create(course=course, name="Mathematics")
        TeachingAssignment.objects.create(teacher=teacher, subject=subj, is_active=True)

        row = self._rows()[0]
        self.assertEqual(set(row.keys()), {"name", "subject_area", "class_range"})

    def test_a_coaching_course_subject_with_no_class_level_still_renders(self):
        teacher = self._teacher("pf_t8", first_name="Coach")
        coaching = Course.objects.create(title="NEET Crash Course", class_level=None)
        subj = Subject.objects.create(course=coaching, name="Biology")
        TeachingAssignment.objects.create(teacher=teacher, subject=subj, is_active=True)

        row = self._rows()[0]
        self.assertEqual(row["subject_area"], "Biology")
        self.assertIsNone(row["class_range"])

    def test_rows_are_sorted_by_name(self):
        for name in ["Zara", "Amit", "Meera"]:
            teacher = self._teacher(f"pf_sort_{name.lower()}", first_name=name)
            course = Course.objects.create(title=f"Course {name}", class_level=10)
            subj = Subject.objects.create(course=course, name="Mathematics")
            TeachingAssignment.objects.create(teacher=teacher, subject=subj, is_active=True)

        names = [r["name"] for r in self._rows()]
        self.assertEqual(names, sorted(names))

    def test_falls_back_to_username_when_the_teacher_has_no_name_set(self):
        teacher = self._teacher("pf_noname")  # first_name/last_name both blank
        course = Course.objects.create(title="Class 10 CBSE", class_level=10)
        subj = Subject.objects.create(course=course, name="Mathematics")
        TeachingAssignment.objects.create(teacher=teacher, subject=subj, is_active=True)

        self.assertEqual(self._rows()[0]["name"], "pf_noname")

    def test_requires_no_authentication(self):
        teacher = self._teacher("pf_anon", first_name="Anon")
        course = Course.objects.create(title="Class 10 CBSE", class_level=10)
        subj = Subject.objects.create(course=course, name="Mathematics")
        TeachingAssignment.objects.create(teacher=teacher, subject=subj, is_active=True)

        # No force_authenticate anywhere in this test — a 401/403 here would
        # mean the guest app can never load this screen at all.
        res = self.client.get(URL)
        self.assertEqual(res.status_code, 200)


class NormalizeSubjectLabelTests(TestCase):
    """Pins `normalize_subject_label` against the REAL messy strings pulled
    from dev's live `courses/public/faculty/` response, not synthetic ones —
    this is exactly the data that first exposed the bug (a teacher's card
    showing "3A: Social Science - History (Our Pasts III), 3A: Social
    Science – History, History" instead of just "History")."""

    def test_a_chapter_code_and_a_parent_category_dash_both_strip(self):
        self.assertEqual(
            normalize_subject_label("3A: Social Science - History (Our Pasts III)"),
            "History",
        )
        self.assertEqual(
            normalize_subject_label("3A: Social Science – History"),  # en dash
            "History",
        )
        self.assertEqual(normalize_subject_label("History"), "History")

    def test_important_english_keeps_the_subject_not_the_textbook_name(self):
        # Note: The opposite rule from Social Science: "English" is already the
        # real subject, and what follows the dash is a textbook/component
        # name. Stripping the WRONG side would show "Main Reader" or
        # "Honeydew" instead of "English" — this is the case a blanket
        # "always keep the last dash segment" rule would get backwards.
        self.assertEqual(
            normalize_subject_label("4A: English – Honeydew (Main Reader)"),
            "English",
        )
        self.assertEqual(
            normalize_subject_label("4C: English – Grammar & Writing Skills"),
            "English",
        )

    def test_a_trailing_textbook_qualifier_strips_with_no_dash_at_all(self):
        self.assertEqual(normalize_subject_label("Mathematics (If Opted)"), "Mathematics")
        self.assertEqual(normalize_subject_label("Hindi ( Aroh I)"), "Hindi")
        self.assertEqual(normalize_subject_label("Hindi (Aroh II)"), "Hindi")

    def test_important_civics_and_political_science_stay_distinct(self):
        # Both come from the same teacher's real assignments and share a
        # "(Political Science)" qualifier, but the BASE names genuinely
        # differ in the source data — the function must not force a merge
        # that isn't evidenced by the strings themselves.
        self.assertEqual(
            normalize_subject_label("3C: Social Science – Civics (Political Science)"),
            "Civics",
        )
        self.assertEqual(
            normalize_subject_label("Political Science (Contemporary World)"),
            "Political Science",
        )

    def test_a_plain_subject_name_with_no_prefix_or_suffix_is_unchanged(self):
        self.assertEqual(normalize_subject_label("Chemistry"), "Chemistry")
        self.assertEqual(normalize_subject_label("Accountancy"), "Accountancy")

    def test_important_the_parenthetical_form_of_the_generic_prefix_also_resolves(self):
        # Note: The bug a first version of this fix missed: "Social Science"
        # can prefix the real topic with a PARENTHESIS instead of a dash —
        # "Social Science (Geography)" — and the plain trailing-paren strip
        # discarded exactly the wrong half, leaving the useless bare
        # "Social Science" instead of "Geography". Confirmed against dev's
        # real data for two different teachers (Arun Thapa, David Sailo),
        # both of whom showed a bare "Social Science" card after the first
        # fix shipped.
        self.assertEqual(
            normalize_subject_label("Social Science (Geography)"), "Geography",
        )
        self.assertEqual(
            normalize_subject_label("Social Science (Civics)"), "Civics",
        )

    def test_a_non_generic_parenthetical_still_keeps_the_subject_not_the_paren(self):
        # The opposite of the case above — "Geography (Physical)" is not
        # "Social Science (X)", so the paren is a qualifier to drop, same as
        # the Mathematics/Hindi cases already covered.
        self.assertEqual(
            normalize_subject_label("Geography (Physical )"), "Geography",
        )

    def test_important_a_malformed_source_name_missing_its_opening_paren(self):
        # A REAL, pre-existing typo in dev's catalog, confirmed by querying
        # the row directly — not a hypothetical. The missing "(" means this
        # cannot reliably be reunited with "Social Science (Geography)", but
        # the stray trailing ")" must not survive into a guest-facing card.
        label = normalize_subject_label("Social Science Geography)")
        self.assertNotIn(")", label)
        self.assertNotIn("(", label)


class PublicFacultyRealWorldDedupTests(TestCase):
    """The view-level version of the same fix: a teacher whose real
    TeachingAssignment rows carry the messy strings above must show a SHORT,
    deduplicated subject_area, not every raw variant."""

    @classmethod
    def setUpTestData(cls):
        role, _ = Role.objects.get_or_create(name="TEACHER")
        cls.teacher = User.objects.create_user(
            username="dedup_t1", email="dedup_t1@example.com",
            password="whatever-9", first_name="Arun", last_name="Thapa",
        )
        UserRole.objects.create(
            user=cls.teacher, role=role, is_active=True, is_primary=True,
        )
        TeacherProfile.objects.create(
            user=cls.teacher, academy_status=TeacherProfile.TRACK_APPROVED,
        )
        course = Course.objects.create(title="Class 8 CBSE", class_level=8)
        for raw_name in [
            "3A: Social Science - History (Our Pasts III)",
            "3A: Social Science – History",
            "History",
        ]:
            subj = Subject.objects.create(course=course, name=raw_name)
            TeachingAssignment.objects.create(
                teacher=cls.teacher, subject=subj, is_active=True,
            )

    def setUp(self):
        self.client = APIClient()
        cache.clear()

    def test_three_raw_spellings_of_one_subject_collapse_to_one(self):
        res = self.client.get(URL)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(len(res.data), 1)
        self.assertEqual(res.data[0]["subject_area"], "History")
