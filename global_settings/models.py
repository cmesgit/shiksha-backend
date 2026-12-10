"""
global_settings/models.py — one editable row of platform-wide settings.

This replaces the env-var ``PAYMENT_PROVIDER`` switch with a database row the
admin can flip live, with no server restart. It holds:

  * the payment mode (free / manual_upi / razorpay),
  * a master "free trial" toggle that forces everything free while on,
  * the platform UPI payee details (for the manual-UPI flow),
  * the Razorpay keys (used only when that mode is live),
  * the platform contact email (subscription / payment notifications).

Read it anywhere with ``GlobalSettings.load()`` — it always returns the single
row, creating it with safe defaults on first access. The table is a single row
keyed on ``pk=1``; ``save()`` enforces that.
"""
from datetime import timedelta

from django.db import models
from django.utils import timezone

from .fields import EncryptedCharField

# Flip these to True one at a time as each provider is fully implemented
# (backend flow + learner UI + verification path). Lives here (not in
# serializers.py) because it gates effective_mode's read-time computation too,
# not just the serializer's save-time validation — one source of truth for
# "is this payment mode actually safe to route real users into."
PAID_MODES_LIVE = {
    "manual_upi": False,
    "razorpay": False,
}


class GlobalSettings(models.Model):
    PAYMENT_FREE = "free"
    PAYMENT_MANUAL_UPI = "manual_upi"
    PAYMENT_RAZORPAY = "razorpay"
    PAYMENT_CHOICES = [
        (PAYMENT_FREE, "Free (no payment)"),
        (PAYMENT_MANUAL_UPI, "Manual UPI + admin approval"),
        (PAYMENT_RAZORPAY, "Razorpay gateway"),
    ]

    # Single-row table: the primary key is always 1 (enforced in save()).
    singleton_id = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False
    )

    # ── Payment mode ──────────────────────────────────────────────────────
    payment_mode = models.CharField(
        max_length=12, choices=PAYMENT_CHOICES, default=PAYMENT_FREE,
        help_text="How money is collected when something is paid for.",
    )
    free_trial_enabled = models.BooleanField(
        default=True,
        help_text=(
            "Master switch. While ON, the whole platform behaves as FREE "
            "(instant access) regardless of the payment mode above. Turn OFF "
            "to start charging using the selected payment mode. Also turns "
            "itself off automatically once the trial window below elapses — "
            "see trial_active / effective_mode."
        ),
    )
    trial_started_at = models.DateTimeField(
        default=timezone.now,
        help_text="When the current free-trial countdown began. Reset this "
                   "(e.g. to restart a 6-month trial from today) via the admin UI.",
    )
    trial_duration_days = models.PositiveIntegerField(
        default=180,
        help_text="Length of the free-trial window in days (default ~6 months).",
    )

    # ── Manual UPI (used when payment_mode = manual_upi) ──────────────────
    upi_id = models.CharField(
        max_length=120, blank=True,
        help_text="Platform VPA the student pays to, e.g. shiksha@okaxis",
    )
    upi_payee_name = models.CharField(max_length=120, blank=True)

    # ── Razorpay (used when payment_mode = razorpay) ──────────────────────
    razorpay_key_id = models.CharField(max_length=120, blank=True)
    # Encrypted at rest (Fernet) — see global_settings/fields.py. max_length is
    # sized for CIPHERTEXT, not the plaintext secret, since Fernet tokens are
    # substantially longer than their input.
    razorpay_key_secret = EncryptedCharField(max_length=500, blank=True)

    # ── Platform contact ──────────────────────────────────────────────────
    platform_email = models.EmailField(
        blank=True,
        help_text="Where subscription / payment notifications are sent.",
    )

    # ── Skill Dev pricing ladder ────────────────────────────────────────
    # Informational display values only while free_trial_enabled is True
    # (booking still charges 0 — see skills.payment_config_views). Tunable
    # here for when the free-launch phase ends.
    skill_intro_session_paise = models.PositiveIntegerField(
        default=9900,
        help_text="First-session-ever intro price with a given expert (₹99 default).",
    )
    skill_bundle_discount_pct = models.PositiveSmallIntegerField(
        default=15,
        help_text="Discount % off rate×remaining-sessions when buying the full track.",
    )

    # ── Live sessions ────────────────────────────────────────────────
    # Single source of truth for every /live room (instant meetings, group
    # sessions, and eventually course classes) — read exclusively through
    # sessions_app.live_rules so this admin panel is the only place limits
    # are set. See that module for how each field is used.
    live_free_minutes_per_join = models.PositiveIntegerField(
        default=15,
        help_text="Minutes a non-enrolled participant gets per join. Hosts are never capped.",
    )
    live_max_participants = models.PositiveIntegerField(
        default=40, help_text="Hard cap on participants per room, enforced at token issue."
    )
    live_max_session_minutes = models.PositiveIntegerField(
        default=90, help_text="Ceiling for the room's own duration, including host extensions."
    )
    live_daily_minutes_per_user = models.PositiveIntegerField(
        default=120, help_text="Daily budget per user. 0 disables the daily limit."
    )
    live_host_extensions_allowed = models.PositiveIntegerField(
        default=2, help_text="How many times a host may extend one session."
    )
    live_host_extension_minutes = models.PositiveIntegerField(
        default=15, help_text="Minutes added to the room's cap per host extension."
    )
    live_max_upload_mb = models.PositiveIntegerField(
        default=25, help_text="Max size of a single file shared inside a live session."
    )
    live_max_files_per_session = models.PositiveIntegerField(
        default=10, help_text="Max files shared inside one live session."
    )
    live_file_retention_days = models.PositiveIntegerField(
        default=2, help_text="Days shared files survive after the session ends."
    )
    live_recording_enabled = models.BooleanField(
        default=False, help_text="Master switch for session recording."
    )
    live_remote_access_enabled = models.BooleanField(
        default=True,
        help_text=(
            "LEGACY path only: the dormant teacher→student screen-control in "
            "sessions_app/remote_control_views.py. This defaults ON but grants "
            "nothing — nothing in the codebase ever sets "
            "GroupSessionParticipant.is_sharing_screen, so every request 409s. "
            "This is NOT the switch for Shiksha Remote (the paired-companion "
            "feature) — that is collaboration_bindings_enabled below, which "
            "defaults OFF. Turning this one off is a kill switch for the "
            "legacy path; turning it on does not enable the new feature."
        ),
    )
    collaboration_bindings_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Shiksha Remote: master switch for the collaboration control plane "
            "(participant bindings, the WS notification channel and everything "
            "built on them). Ships OFF and must stay off until the release "
            "gates in docs/architecture/shiksha-remote/ are met. While off, "
            "every collaboration route answers 404 — the feature is not "
            "merely forbidden, it is absent."
        ),
    )
    collaboration_control_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Shiksha Remote: the narrower kill switch, for screen CONTROL "
            "only (RC-008). Both this and collaboration_bindings_enabled "
            "must be on before any grant can be requested, approved, "
            "activated or renewed; turning this off invalidates new leases "
            "while leaving bindings and the notification socket working, so "
            "an operator can stop every control session mid-incident "
            "without blanking the room UI for everyone. Stopping an existing "
            "grant keeps working while this is off — otherwise flipping it "
            "would strand live grants instead of ending them."
        ),
    )
    collaboration_transfers_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Shiksha Remote: private file sending inside a meeting (RC-017). "
            "Needs collaboration_bindings_enabled too. While off, nobody can "
            "offer, accept or start a file; a send already under way can "
            "still be cancelled and still gets its receipt recorded. Ships "
            "OFF until the release gate."
        ),
    )
    collaboration_durable_transfers_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Shiksha Remote: large private files, uploaded to quarantine "
            "storage and malware-scanned before the recipient can download "
            "them (RC-019). Needs collaboration_transfers_enabled too, AND a "
            "configured COLLAB_DURABLE_STORAGE and COLLAB_CLAMD_ADDRESS on "
            "the server — without both, durable offers are refused however "
            "this is set. Ships OFF."
        ),
    )
    durable_transfer_max_bytes = models.PositiveBigIntegerField(
        default=100 * 1024 * 1024,
        help_text="Largest file a durable private transfer may carry (bytes).",
    )
    durable_transfer_quota_bytes = models.PositiveBigIntegerField(
        default=1024 * 1024 * 1024,
        help_text=(
            "Most durable-transfer bytes one sender may hold in storage at "
            "once, counted from upload start until deletion is confirmed."
        ),
    )
    durable_transfer_retention_days = models.PositiveSmallIntegerField(
        default=7,
        help_text=(
            "Days a scanned, clean durable file stays downloadable by its "
            "recipient before it is deleted."
        ),
    )
    live_chat_enabled = models.BooleanField(
        default=True, help_text="Master switch for in-room chat."
    )
    live_screenshare_enabled = models.BooleanField(
        default=True, help_text="Master switch for screen sharing."
    )
    live_show_first_visit_tour = models.BooleanField(
        default=True, help_text="Show the first-visit product tour in the live room."
    )
    live_host_policy = models.CharField(
        max_length=24,
        default="teachers_and_enrolled",
        choices=[
            ("anyone", "Any signed-in user"),
            ("teachers_and_enrolled", "Teachers and enrolled learners"),
            ("teachers_only", "Teachers only"),
        ],
        help_text="Who may host (create/start) a live room.",
    )
    live_launch_free_mode = models.BooleanField(
        default=True,
        help_text="Launch promo: nobody is time-capped, whatever the values above say.",
    )

    # ── Product tours ──────────────────────────────────────────────────
    # Separate from live_show_first_visit_tour, which remains the live-room
    # sub-switch — see TOUR_SYSTEM_SPEC.md §4.3. Effective gate for the
    # live-room tour is tours_enabled AND live_show_first_visit_tour.
    tours_enabled = models.BooleanField(
        default=True, help_text="Master switch for all product tours across every app."
    )

    # ── Quiz system v2 (design_handoff_quiz_system) ─────────────────────
    # ai_question_drafting_enabled gates the existing "Generate with AI"
    # question-drafting path, which stays in the codebase but is
    # admin-controlled rather than always-on (PROMPT.md non-negotiable #6 —
    # the AI path itself is never removed, only fenced behind this switch).
    # It remains OFF by default, deliberately.
    #
    # quiz_v2_enabled is ON as of Phase 10 (migration 0008). Note: It gates
    # NOTHING: the rebuilt teacher builder, student hub, attempt and results
    # screens all shipped unconditionally, and the only mention of this flag
    # outside admin settings is the default shape in each app's AuthContext.
    # It is now a truthful record that v2 is the shipped system rather than a
    # switch — leaving it False said "v2 is off" while v2 was live, which is
    # worse than useless. Turning it off will NOT roll anything back; that
    # takes a deploy. Remove the field once a release has passed with no need
    # for it (BUILD_GUIDE Phase 10 item 3).
    quiz_v2_enabled = models.BooleanField(
        default=True,
        help_text=(
            "Records that the redesigned quiz system is live. Gates nothing — "
            "the v2 screens ship unconditionally; turning this off does not "
            "revert them."
        ),
    )
    # Counselling: does a student's booking need the counsellor to approve it?
    #
    # OFF by default, and deliberately so. Today a booking is created
    # CONFIRMED and the student walks away with a slot; turning this on makes
    # them wait for a human. That is a product decision, not a bug fix, so the
    # capability ships inert and someone chooses to flip it.
    #
    # The counsellor console's Requests tab reads pending appointments either
    # way — with this off it simply stays empty, which is honest.
    counselling_booking_requires_approval = models.BooleanField(
        default=False,
        help_text=(
            "When ON, a student's booking is created as Pending and only "
            "becomes Confirmed once the counsellor approves it. When OFF "
            "(default) bookings are confirmed instantly, as today."
        ),
    )

    ai_question_drafting_enabled = models.BooleanField(
        default=False, help_text="Gate for the 'Generate with AI' question-drafting flow."
    )

    # ── Content Studio (design_handoff_content_studio) ──────────────────
    # Gates the restructured admin CMS — the four-group nav, the home
    # screen, the split page editor, Labels, Pictures and Exams — while it
    # is built out phase by phase (BUILD_GUIDE Phase 0 item 2). Unlike
    # quiz_v2_enabled above, this one is a REAL gate: every Content Studio
    # screen checks it, and with it OFF the existing eight-tab CMS is what
    # renders. It ships OFF and stays OFF until Phase 9 flips the default,
    # so a half-built Studio never reaches an admin mid-rebuild.
    content_studio_enabled = models.BooleanField(
        default=True,
        help_text=(
            "Master switch for the restructured Content Studio CMS. While OFF, "
            "the remaining Content panel tabs are shown instead."
        ),
    )

    # ── Google sign-in (design_handoff_google_oauth) ────────────────────
    # A REAL gate: the OAuth endpoint refuses outright while this is OFF.
    #
    # Note: This flag CANNOT gate the button on the login screen. `feature_flags`
    # only rides the authenticated GET /accounts/me/, and there is no public
    # settings endpoint — the login screen is pre-auth, so it has nothing to
    # read. The button is gated client-side on the build-time
    # VITE_GOOGLE_CLIENT_ID instead, and this flag is the server-side half.
    # Both are required; neither alone is sufficient.
    google_oauth_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Master switch for Google sign-in. While OFF the OAuth endpoint "
            "refuses every request, regardless of what the frontend renders."
        ),
    )

    # ── Public Quiz Hub (design_handoff_public_quiz_hub) ────────────────
    # Gates the public site's /quiz Quiz Hub AND the admin question-bank
    # authoring screens that feed it. Like content_studio_enabled and unlike
    # quiz_v2_enabled, this is a REAL gate: every public endpoint and every
    # new admin screen checks it.
    #
    # Note: Default flipped to True in phase 9 (migration 0012). It is no longer
    # a launch gate — the hub has shipped — it is a KILL SWITCH. Turning it
    # off makes every public quiz endpoint return 503 and /quiz render a
    # short "unavailable" notice. The old "coming soon" placeholder is gone,
    # because it promised a feature that now exists.
    #
    # It does NOT gate anything older: the academy quiz system, the teacher
    # question bank and the admin review queue all keep working
    # unconditionally whatever this says.
    public_quiz_hub_enabled = models.BooleanField(
        default=True,
        help_text=(
            "Master switch for the public Quiz Hub at /quiz and the admin "
            "question-bank authoring screens behind it. Turning this OFF "
            "takes the public quiz pages down and returns 503 from every "
            "public quiz endpoint — it does not affect the academy."
        ),
    )

    # ── Live Ticker (design_handoff_live_ticker) ────────────────────────
    # Gates the CMS-driven promo ticker across all eight of its slots: the
    # navbar strip, the homepage hero grid and band, the courses rail, the
    # footer, the student dashboard rail, and the two auth screens.
    #
    # Like content_studio_enabled and unlike quiz_v2_enabled, this is a REAL
    # gate: every ticker surface checks it.
    #
    # Note: Default flipped to True in phase 9 (migration 0015). It is no longer
    # a launch gate — all eight slots have shipped — it is a KILL SWITCH.
    # Turning it off makes every ticker surface render nothing and leaves the
    # navbar strip exactly as it was before this feature existed.
    #
    # Note: Unlike every other flag here, this one is ALSO in
    # PublicConfigView.PUBLIC_FLAGS (global_settings/views.py). Two of the
    # eight slots — Auth · login and Auth · signup — are pre-auth screens,
    # and `feature_flags` only rides the authenticated GET /accounts/me/.
    # Gating those on feature_flags alone would leave them ungated for
    # exactly the visitors who see them. Adding it to the allowlist is a
    # deliberate decision to make this one flag public; read that view's
    # docstring before adding a second.
    live_ticker_enabled = models.BooleanField(
        default=True,
        help_text=(
            "Master switch for the CMS live ticker across all its slots — the "
            "navbar strip, homepage hero and band, courses rail, footer, "
            "student dashboard rail and the login/signup screens. While OFF, "
            "none of them render and the existing announcement strip is "
            "unaffected."
        ),
    )

    # ── Admission Abroad (career counselling v3) ────────────────────────
    # Gates the public study-abroad directory at /admission/abroad.
    #
    # PUBLIC rather than on `feature_flags` for the same reason as the two
    # flags above: the directory is a logged-out marketing surface, so a flag
    # delivered on /accounts/me/ would be absent for exactly the visitors who
    # see it. It is read from /api/public-config/.
    #
    # Ships OFF. The screen renders real, cited data, but the study-abroad
    # content around it is not finished — the country guides and the phase
    # index come from a source document that still needs a human pass, and
    # it names live immigration instruments with no date stamp. An admin
    # turns this on when that content is ready, without a deploy.
    admission_abroad_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Master switch for the public Admission Abroad directory at "
            "/admission/abroad — 100 QS-ranked institutions across 51 "
            "countries. While OFF the route is not reachable and the entry "
            "points to it are hidden. Does not affect Admission in India."
        ),
    )

    # ── Explore community verification (shiksha-backend/docs/EXPLORE_VERIFICATION.md) ─
    # Gates the community verification of Explore uploads: the Verify page,
    # the Verified/Unverified badges on cards and the document page, the
    # status filter row, the specialization requests and the admin settings
    # screen.
    #
    # Like content_studio_enabled and unlike quiz_v2_enabled, this is a REAL
    # gate: every verification surface and endpoint checks it, and the
    # endpoints 404 rather than 403 while it is off.
    #
    # Note: PUBLIC as well as on `feature_flags`, for the same reason as
    # live_ticker_enabled and admission_abroad_enabled above: the Explore
    # library is browsable by anonymous visitors, who see the badges. A flag
    # delivered only on the authenticated /accounts/me/ would be absent for
    # exactly the people the badges are for. Read PublicConfigView's docstring
    # before adding a fourth.
    #
    # Ships OFF. Nothing about Explore changes while it is off — uploads keep
    # going live immediately with no status of any kind, exactly as before.
    explore_verification_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Master switch for community verification of Explore uploads — "
            "the Verify page, the Verified/Unverified badges, specialization "
            "requests and the verification admin screen. While OFF, uploads "
            "go live with no status, as before. Does not affect Research Hub, "
            "which has its own formal review."
        ),
    )

    # ── Admin v2 (design_handoff_admin_counsellor) ──────────────────────
    # Gates the restructured Admin console IA — the ten-area top nav that
    # replaces today's nine-group sidebar — while it is built out phase by
    # phase. Like content_studio_enabled and unlike quiz_v2_enabled, this is
    # a REAL gate: with it OFF, AdminLayout renders the existing sidebar
    # byte-for-byte, so a half-migrated nav never reaches an admin mid-rebuild.
    #
    # Note: It gates NAVIGATION ONLY. Every underlying route keeps working at its
    # current path whichever way this is set — the redesign regroups existing
    # screens rather than replacing them, so a bookmark, a deep link or a
    # notification URL must never depend on this flag.
    #
    # Note: Flipping this needs a RE-LOGIN to take effect in Admin-dashboard:
    # its AuthContext.bootstrap() restores `user` from localStorage and never
    # refetches /accounts/me/, so feature_flags is frozen at login. See
    # CLAUDE.md rule 8 — pre-existing, but it makes a flag flip look broken.
    admin_v2_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Master switch for the restructured Admin console navigation — "
            "ten top-level areas in place of the current sidebar. While OFF "
            "the existing sidebar renders unchanged. Affects navigation only; "
            "every admin route stays reachable at its current path either way."
        ),
    )

    # ── Dashboards v2 (design_handoff_dashboards_v2) ────────────────────
    # Gates the redesigned student and teacher dashboard homes while they are
    # built out. Like content_studio_enabled and admin_v2_enabled, and unlike
    # quiz_v2_enabled, this is a REAL gate: with it OFF the v2 routes are not
    # reachable at all and the existing dashboards render unchanged.
    #
    # Note: Unlike admin_v2_enabled this does NOT gate navigation only — the v2
    # screens live at their own routes (/v2 and /teacher/v2) ALONGSIDE the
    # originals rather than replacing them. So with the flag OFF those two
    # paths 404 into the dashboard redirect, and with it ON they render. No
    # existing path changes meaning either way.
    #
    # Note: Both dashboard apps refetch /accounts/me/ on mount, so unlike the
    # Admin console (CLAUDE.md rule 8) flipping this does NOT require a
    # re-login — but it does require a reload of an already-open tab.
    dashboards_v2_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Master switch for the redesigned student and teacher dashboard "
            "homes. While OFF the v2 routes are unreachable and the existing "
            "dashboards render unchanged. Adds routes; changes none."
        ),
    )

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Global settings"
        verbose_name_plural = "Global settings"

    def __str__(self):
        return f"Global settings (mode={self.effective_mode})"

    def save(self, *args, **kwargs):
        self.singleton_id = 1
        super().save(*args, **kwargs)

    @property
    def trial_ends_at(self):
        return self.trial_started_at + timedelta(days=self.trial_duration_days)

    @property
    def trial_days_remaining(self):
        """Whole days left, floored at 0 (never negative once expired)."""
        remaining = self.trial_ends_at - timezone.now()
        return max(0, remaining.days)

    @property
    def trial_active(self):
        """Whether the countdown itself is still within its window.

        Distinct from ``free_trial_enabled`` (the manual override an admin can
        flip early) — this is purely date math, combined with the manual
        switch in ``effective_mode`` below.
        """
        return self.free_trial_enabled and timezone.now() < self.trial_ends_at

    @property
    def effective_mode(self):
        """The payment mode actually in force right now.

        Free while ``trial_active`` (manual switch ON and still inside the
        countdown window). Once the trial ends — by date or by the admin
        manually flipping the switch — falls through to ``payment_mode``, but
        ONLY if that mode is actually implemented end-to-end (PAID_MODES_LIVE).
        Neither manual_upi nor razorpay is wired yet, so this fails OPEN to
        free rather than silently routing real users into a payment flow that
        can't complete — the admin UI is responsible for surfacing "trial
        expired, no live payment method" so a human notices and acts.
        """
        if self.trial_active:
            return self.PAYMENT_FREE
        if PAID_MODES_LIVE.get(self.payment_mode, True):
            return self.payment_mode
        return self.PAYMENT_FREE

    @classmethod
    def load(cls):
        """Return the single settings row, creating it with defaults if absent."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj
