"""Tests for the RBAC + forum-hardening work.

Run with: DJANGO_SETTINGS_MODULE=config.settings_test ... manage.py test forum
"""
import json

from django.test import TestCase, Client
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import User, Role, UserRole, Permission, RolePermission
from forum.models import Follow, ForumCategory, ForumProfile, ForumPost, Reply, Report
from forum.moderation_views import _remove_content


def auth_client(user):
    c = Client()
    c.cookies["access"] = str(RefreshToken.for_user(user).access_token)
    return c


class RBACModelTests(TestCase):
    def setUp(self):
        self.mod_role = Role.objects.get(name="MODERATOR")
        self.admin_role = Role.objects.get(name="ADMIN")

    def test_seed_created_permissions_and_mappings(self):
        # Scoped to the Forum/Roles categories so later seeds (e.g. the
        # documents app's Explore perms) don't perturb these baseline counts.
        self.assertEqual(
            Permission.objects.filter(category__in=["Forum", "Roles"]).count(), 13)
        self.assertEqual(
            RolePermission.objects.filter(
                role=self.mod_role, permission__category="Forum").count(), 10)
        self.assertEqual(
            RolePermission.objects.filter(
                role=self.admin_role, permission__category__in=["Forum", "Roles"]).count(), 13)

    def test_has_permission_for_moderator(self):
        u = User.objects.create(email="m@t.com", username="m")
        UserRole.objects.create(user=u, role=self.mod_role)
        u = User.objects.get(pk=u.pk)
        self.assertTrue(u.has_permission("forum.moderate"))
        self.assertFalse(u.has_permission("roles.manage"))

    def test_staff_holds_all_permissions(self):
        s = User.objects.create(email="s@t.com", username="s", is_staff=True)
        self.assertTrue(s.has_permission("roles.manage"))
        # Staff implicitly hold every seeded permission (forum + roles + docs …).
        self.assertEqual(len(s.get_permissions()), Permission.objects.count())

    def test_plain_user_holds_none(self):
        p = User.objects.create(email="p@t.com", username="p")
        self.assertFalse(p.has_permission("forum.moderate"))


class RBACEndpointTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create(
            email="admin@t.com", username="admin", is_staff=True)
        self.target = User.objects.create(email="t@t.com", username="target")
        self.c = auth_client(self.admin)

    def test_assign_and_revoke_moderator(self):
        r = self.c.post(
            f"/api/accounts/admin/users/{self.target.id}/roles/",
            data=json.dumps({"role": "MODERATOR"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertTrue(User.objects.get(pk=self.target.pk).has_permission("forum.moderate"))

        r = self.c.delete(f"/api/accounts/admin/users/{self.target.id}/roles/MODERATOR/")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(User.objects.get(pk=self.target.pk).has_permission("forum.moderate"))

    def test_admin_cannot_revoke_own_admin_role(self):
        Role.objects.get_or_create(name="ADMIN")
        UserRole.objects.get_or_create(
            user=self.admin, role=Role.objects.get(name="ADMIN"))
        r = self.c.delete(f"/api/accounts/admin/users/{self.admin.id}/roles/ADMIN/")
        self.assertEqual(r.status_code, 400)

    def test_create_custom_role_with_permissions(self):
        r = self.c.post(
            "/api/accounts/admin/roles/",
            data=json.dumps({"name": "editor", "permissions": ["forum.reports.view"]}),
            content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["name"], "EDITOR")
        self.assertIn("forum.reports.view", r.json()["permissions"])

    def test_non_admin_blocked(self):
        plain = User.objects.create(email="x@t.com", username="x")
        r = auth_client(plain).get("/api/accounts/admin/roles/")
        self.assertEqual(r.status_code, 403)


class ForumHardeningTests(TestCase):
    def setUp(self):
        self.author = User.objects.create(
            email="au@t.com", username="au", is_verified=True)
        self.reporter = User.objects.create(
            email="rp@t.com", username="rp", is_verified=True)
        self.post = ForumPost.objects.create(
            author=self.author, title="A question", content="body",
            kind=ForumPost.KIND_QUESTION)
        self.answer = Reply.objects.create(
            post=self.post, author=self.author, content="ans",
            kind=Reply.KIND_ANSWER)

    def test_reply_soft_delete_hides_from_list_and_counts(self):
        c = auth_client(self.author)
        self.assertEqual(c.get(f"/api/forum/threads/{self.post.id}/comments/").json()["count"], 1)
        _remove_content(Reply.objects.get(pk=self.answer.id))
        self.assertTrue(Reply.objects.get(pk=self.answer.id).is_removed)
        self.assertEqual(c.get(f"/api/forum/threads/{self.post.id}/comments/").json()["count"], 0)
        self.assertEqual(c.get(f"/api/forum/threads/{self.post.id}/").json()["answer_count"], 0)

    def test_removing_accepted_answer_clears_solved(self):
        self.post.accepted_reply = self.answer
        self.post.is_solved = True
        self.post.save()
        _remove_content(Reply.objects.get(pk=self.answer.id))
        self.post.refresh_from_db()
        self.assertIsNone(self.post.accepted_reply_id)
        self.assertFalse(self.post.is_solved)

    def test_self_report_blocked(self):
        c = auth_client(self.author)
        r = c.post("/api/forum/report/",
                   data=json.dumps({"target_type": "question", "target_id": self.post.id, "reason": "spam"}),
                   content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_duplicate_report_deduped(self):
        c = auth_client(self.reporter)
        payload = json.dumps({"target_type": "question", "target_id": self.post.id, "reason": "spam"})
        self.assertEqual(c.post("/api/forum/report/", data=payload, content_type="application/json").status_code, 201)
        self.assertEqual(c.post("/api/forum/report/", data=payload, content_type="application/json").status_code, 200)
        self.assertEqual(Report.objects.filter(resolved=False).count(), 1)

    def test_thread_create_rejects_svg_attachment(self):
        # _save_attachments previously accepted any file with no type check
        # at all (and .svg was explicitly treated as a valid "image" even
        # though it can carry a <script>) — svg is now excluded outright.
        from django.core.files.uploadedfile import SimpleUploadedFile
        from forum.models import Attachment
        c = auth_client(self.author)
        payload = SimpleUploadedFile("evil.svg", b"<svg onload=alert(1)></svg>", content_type="image/svg+xml")
        r = c.post("/api/forum/threads/create/",
                   data={"title": "A new question", "body": "body text", "files": payload})
        self.assertEqual(r.status_code, 201)
        post_id = r.json()["id"]
        self.assertEqual(Attachment.objects.filter(post_id=post_id).count(), 0)

    def test_thread_create_accepts_real_png_attachment(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from forum.models import Attachment
        c = auth_client(self.author)
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        payload = SimpleUploadedFile("photo.png", png_bytes, content_type="image/png")
        r = c.post("/api/forum/threads/create/",
                   data={"title": "Another question", "body": "body text", "files": payload})
        self.assertEqual(r.status_code, 201)
        post_id = r.json()["id"]
        att = Attachment.objects.get(post_id=post_id)
        self.assertEqual(att.kind, Attachment.KIND_IMAGE)

    def test_dashboard_shape(self):
        r = auth_client(self.author).get("/api/forum/dashboard/")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["stats"]["questions_asked"], 1)
        self.assertEqual(len(d["engagement"]), 7)
        self.assertIn("recent_activity", d)
        # Weekly deltas powering the dashboard trend pills.
        for k in ("questions_this_week", "answers_this_week", "saved_this_week"):
            self.assertIn(k, d["stats"])
        # The question created in setUp is within the last 7 days.
        self.assertEqual(d["stats"]["questions_this_week"], 1)

    def test_me_exposes_permissions(self):
        r = auth_client(self.author).get("/api/forum/me/")
        self.assertIn("is_moderator", r.json())
        self.assertIn("permissions", r.json())

    def test_me_resolves_followed_categories_and_questions(self):
        category = ForumCategory.objects.create(name="Physics", slug="physics")
        Follow.objects.create(
            user=self.author, target_type=Follow.TARGET_CATEGORY,
            target_key=category.slug)
        Follow.objects.create(
            user=self.author, target_type=Follow.TARGET_QUESTION,
            target_key=str(self.post.id))
        # A dangling follow (target since deleted) must be dropped, not crash.
        Follow.objects.create(
            user=self.author, target_type=Follow.TARGET_QUESTION,
            target_key="999999")
        Follow.objects.create(
            user=self.author, target_type=Follow.TARGET_CATEGORY,
            target_key="ghost-category")

        following = auth_client(self.author).get("/api/forum/me/").json()["following"]

        # `id` must be the SLUG — the same public id ForumCategorySerializer
        # emits and the only thing FollowCategoryView accepts. Returning the
        # numeric pk here silently broke the Follow button on every refresh.
        self.assertEqual(
            following["categories"],
            [{"id": "physics", "slug": "physics", "name": "Physics"}])
        self.assertEqual(
            following["questions"],
            [{"id": self.post.id, "title": self.post.title}])

    def test_me_category_id_matches_the_list_endpoints_id(self):
        """The followed-set is compared against the card's `id` on the client,
        so these two endpoints must agree on what a category's id is."""
        category = ForumCategory.objects.create(name="Physics", slug="physics")
        Follow.objects.create(
            user=self.author, target_type=Follow.TARGET_CATEGORY,
            target_key=category.slug)
        client = auth_client(self.author)

        followed = client.get("/api/forum/me/").json()["following"]["categories"]
        listed = client.get("/api/forum/categories/").json()["results"]

        by_id = {c["id"] for c in listed}
        self.assertTrue(followed)
        self.assertIn(followed[0]["id"], by_id)
        # And the id it agrees on is one the follow route actually resolves.
        self.assertEqual(
            client.post(f"/api/forum/categories/{followed[0]['id']}/follow/").status_code,
            200)


class UpdateCommentTests(TestCase):
    """Editing an existing answer/comment (`Reply`, either `kind`). Delete
    already existed for both; edit did not exist at all before this."""

    def setUp(self):
        self.author = User.objects.create(
            email="uc-au@t.com", username="uc-au", is_verified=True)
        self.other = User.objects.create(
            email="uc-ot@t.com", username="uc-ot", is_verified=True)
        self.staff = User.objects.create(
            email="uc-st@t.com", username="uc-st", is_verified=True, is_staff=True)
        self.post = ForumPost.objects.create(
            author=self.author, title="A question", content="body",
            kind=ForumPost.KIND_QUESTION)
        self.answer = Reply.objects.create(
            post=self.post, author=self.author, content="original answer",
            kind=Reply.KIND_ANSWER)
        self.comment = Reply.objects.create(
            post=self.post, author=self.author, content="original comment",
            kind=Reply.KIND_COMMENT, reply_to=self.answer)

    def _update(self, user, reply, content):
        return auth_client(user).patch(
            f"/api/forum/comments/{reply.id}/update/",
            data=json.dumps({"content": content}),
            content_type="application/json")

    def test_owner_can_edit_answer(self):
        r = self._update(self.author, self.answer, "edited answer")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["content"], "edited answer")
        self.answer.refresh_from_db()
        self.assertEqual(self.answer.content, "edited answer")

    def test_owner_can_edit_comment(self):
        r = self._update(self.author, self.comment, "edited comment")
        self.assertEqual(r.status_code, 200)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.content, "edited comment")

    def test_non_owner_cannot_edit(self):
        r = self._update(self.other, self.answer, "hijacked")
        self.assertEqual(r.status_code, 403)
        self.answer.refresh_from_db()
        self.assertEqual(self.answer.content, "original answer")

    def test_staff_can_edit_others_reply(self):
        r = self._update(self.staff, self.answer, "moderated edit")
        self.assertEqual(r.status_code, 200)
        self.answer.refresh_from_db()
        self.assertEqual(self.answer.content, "moderated edit")

    def test_blank_content_rejected(self):
        r = self._update(self.author, self.answer, "")
        self.assertEqual(r.status_code, 400)
        self.answer.refresh_from_db()
        self.assertEqual(self.answer.content, "original answer")

    # --- an edit is a write: same gates as creating a reply -------------

    def test_flagged_edit_refused_and_original_kept(self):
        r = self._update(self.author, self.answer, "selling the leaked paper, dm me")
        self.assertEqual(r.status_code, 400)
        self.answer.refresh_from_db()
        self.assertEqual(self.answer.content, "original answer")

    def test_locked_thread_refuses_author_edit(self):
        ForumPost.objects.filter(pk=self.post.pk).update(is_locked=True)
        r = self._update(self.author, self.comment, "late edit")
        self.assertEqual(r.status_code, 403)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.content, "original comment")

    def test_locked_thread_still_editable_by_staff(self):
        ForumPost.objects.filter(pk=self.post.pk).update(is_locked=True)
        r = self._update(self.staff, self.comment, "moderated")
        self.assertEqual(r.status_code, 200)

    def test_banned_author_cannot_edit(self):
        ForumProfile.objects.update_or_create(
            user=self.author, defaults={"is_banned": True})
        r = self._update(self.author, self.answer, "edit while banned")
        self.assertEqual(r.status_code, 403)
        self.answer.refresh_from_db()
        self.assertEqual(self.answer.content, "original answer")

    def test_removed_reply_cannot_be_edited_back(self):
        Reply.objects.filter(pk=self.answer.pk).update(is_removed=True)
        r = self._update(self.author, self.answer, "back again")
        self.assertEqual(r.status_code, 404)

    def test_edit_shows_on_thread_reload(self):
        self._update(self.author, self.answer, "edited answer")
        self._update(self.author, self.comment, "edited comment")
        data = auth_client(self.author).get(f"/api/forum/threads/{self.post.id}/").json()
        self.assertEqual(data["answers"][0]["content"], "edited answer")
        self.assertEqual(data["comments"][0]["content"], "edited comment")


class UpdateThreadGateTests(TestCase):
    """Editing a thread passes the same gates as creating one, plus lock and
    removal, so an edit can't be used to slip past moderation."""

    def setUp(self):
        self.author = User.objects.create(
            email="ut-au@t.com", username="ut-au", is_verified=True)
        self.other = User.objects.create(
            email="ut-ot@t.com", username="ut-ot", is_verified=True)
        self.staff = User.objects.create(
            email="ut-st@t.com", username="ut-st", is_verified=True, is_staff=True)
        self.post = ForumPost.objects.create(
            author=self.author, title="Original title", content="original body",
            kind=ForumPost.KIND_QUESTION)

    def _put(self, user, title="Edited title", body="edited body"):
        return auth_client(user).put(
            f"/api/forum/threads/{self.post.id}/",
            data=json.dumps({"title": title, "body": body, "tags": []}),
            content_type="application/json")

    def _unchanged(self):
        self.post.refresh_from_db()
        self.assertEqual(self.post.title, "Original title")
        self.assertEqual(self.post.content, "original body")

    def test_owner_can_edit(self):
        r = self._put(self.author)
        self.assertEqual(r.status_code, 200)
        self.post.refresh_from_db()
        self.assertEqual(self.post.title, "Edited title")
        self.assertEqual(self.post.content, "edited body")

    def test_non_owner_cannot_edit(self):
        self.assertEqual(self._put(self.other).status_code, 403)
        self._unchanged()

    def test_flagged_body_refused_and_original_kept(self):
        r = self._put(self.author, body="selling the leaked paper, dm me")
        self.assertEqual(r.status_code, 400)
        self._unchanged()

    def test_flagged_title_refused_and_original_kept(self):
        r = self._put(self.author, title="leaked question paper here")
        self.assertEqual(r.status_code, 400)
        self._unchanged()

    def test_banned_author_cannot_edit(self):
        ForumProfile.objects.update_or_create(
            user=self.author, defaults={"is_banned": True})
        self.assertEqual(self._put(self.author).status_code, 403)
        self._unchanged()

    def test_locked_thread_refuses_author(self):
        ForumPost.objects.filter(pk=self.post.pk).update(is_locked=True)
        self.assertEqual(self._put(self.author).status_code, 403)
        self._unchanged()

    def test_locked_thread_still_editable_by_staff(self):
        ForumPost.objects.filter(pk=self.post.pk).update(is_locked=True)
        self.assertEqual(self._put(self.staff).status_code, 200)

    def test_removed_thread_cannot_be_edited_back(self):
        ForumPost.objects.filter(pk=self.post.pk).update(is_removed=True)
        self.assertEqual(self._put(self.author).status_code, 404)
