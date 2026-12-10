"""Account API views: sign-up, email verification, sign-in tokens,
password reset, profiles, and the admin user screens.

URLs are in accounts/urls.py. Personal and academic details live on the
active LearnerProfile, not on User; `_profile_target` picks the right row.

Password reset is three steps: request (emails a 6-digit code), verify
(swaps the code for a short-lived ticket), confirm (sets the new password).
The request step always answers 200 so it cannot be used to find out which
emails have accounts.
"""
import json
import os
import logging
import uuid
from accounts.email_utils import send_gmail
from rest_framework import status
from rest_framework.permissions import BasePermission, IsAuthenticated, AllowAny, IsAdminUser
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone
from django.contrib.auth import authenticate
from django.shortcuts import redirect
from django.db import transaction

logger = logging.getLogger(__name__)

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError, PermissionDenied
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import TokenError

from django.db import models
from django.db.models import Prefetch

from enrollments.models import Enrollment

from accounts.audit import log_auth_event
from accounts.models import (
    AuthEvent,
    User,
    EmailVerificationToken,
    Role,
    UserRole,
)

from accounts.throttles import (
    LoginRateThrottle,
    ResendVerificationRateThrottle,
    SignupRateThrottle,
    PasswordResetRequestRateThrottle,
    PasswordResetVerifyRateThrottle,
)

from .serializers import (
    default_learner,
    SignupSerializer,
    UserMeSerializer,
    StudentFormFillupSerializer,
    TeacherFormFillupSerializer,
    TeacherListSerializer,
    ChangePasswordSerializer,
    PasswordResetRequestSerializer,
    PasswordResetVerifySerializer,
    PasswordResetConfirmSerializer,
    AdminUserListSerializer,
    AdminUserDetailSerializer,
    AdminUserUpdateSerializer,
    TeacherApprovalSerializer,
)

from .permissions import IsAdmin

from .models import TeacherProfile, LearnerProfile, PasswordResetCode, TeacherCourseApplication, TeacherSkillApplication

from .permissions import IsEmailVerified

# Active-profile resolver (lives with the new login flow)
from .auth_flow import get_active_profile

# Indian states and districts data
from .indian_states_data import STATES_WITH_DISTRICTS


def _profile_target(request):
    """Personal/academic data now lives on the ACTIVE LearnerProfile.

    Returns the learner profile selected in the JWT; falls back to the
    account's default LearnerProfile when no profile is active in the token.
    """
    learner = get_active_profile(request)
    if learner is not None:
        return learner
    return default_learner(request.user)


# =====================================================
# Verified users only
# =====================================================
#
# MeView now lives in accounts/auth_flow.py (context-aware: it echoes the
# active profile + context from the JWT). Import it from there in urls.py.
# Profile/avatar edits go through StudentProfileView / TeacherProfileView.


def _api_base_url(request):
    """Absolute base URL of THIS api host, for building emailed links.

    An explicit API_BASE_URL still wins, so deployments that pin it are
    unaffected. Otherwise we derive it from the incoming request rather than
    falling back to the hardcoded "https://api.shikshacom.com" this used to
    use: on the dev droplet, with no API_BASE_URL exported, that default made
    dev signups email PRODUCTION verification links, so clicking one verified
    nothing on the environment that had sent it. Deriving from the request is
    also what both callers' docstrings always claimed to do.
    """
    explicit = os.getenv("API_BASE_URL")
    if explicit:
        return explicit.rstrip("/")
    return request.build_absolute_uri("/").rstrip("/")


# =====================================================
# SIGNUP — PUBLIC
# =====================================================

class SignupView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [SignupRateThrottle]

    def _get_api_base_url(self, request):
        return _api_base_url(request)

    def post(self, request):
        # Free the email if a previous unverified signup was abandoned.
        # Matches the 24h token expiry so real duplicates still get rejected.
        # NOTE: filter includes is_verified=False so verified users are never
        # deleted — important for the add-to-existing flow.
        from datetime import timedelta
        email = (request.data.get("email") or "").strip().lower()
        if email:
            User.objects.filter(
                email__iexact=email,
                is_verified=False,
                date_joined__lt=timezone.now() - timedelta(hours=24),
            ).delete()

        serializer = SignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            user = serializer.save()

            # Only generate a verification token for unverified accounts.
            # Add-to-existing flows operate on a verified account — skip.
            if not user.is_verified:
                EmailVerificationToken.objects.filter(user=user).delete()
                token = EmailVerificationToken.generate(user)
            else:
                token = None

        # ── Add-to-existing (verified account): no email, go straight to login ──
        if token is None:
            return Response(
                {"detail": "Identity added successfully. Please log in."},
                status=status.HTTP_200_OK,
            )

        # ── New account: send verification email ──────────────────────────
        base_url = self._get_api_base_url(request)
        verify_link = (
            f"{base_url}/api/accounts/verify-email/?token={token.token}"
        )

        html = f"""
        <h2>Verify your email</h2>
        <p>Click the button below:</p>
        <a href="{verify_link}" style="padding:10px 15px;background:#2563eb;color:white;text-decoration:none;border-radius:5px;">
            Verify Email
        </a>
        """

        try:
            send_gmail(
                to=user.email,
                subject="Verify your email",
                message_text=f"Click to verify:\n{verify_link}",
                html=html,
            )
        except Exception as e:
            logger.error(f"Failed to send verification email to {user.email}: {e}")
            return Response(
                {"detail": "Signup successful, but we couldn't send the verification email. Please use 'Resend Verification' to get your email."},
                status=status.HTTP_201_CREATED,
            )

        return Response(
            {"detail": "Signup successful. Please verify your email."},
            status=status.HTTP_201_CREATED,
        )


# =====================================================
# LOGIN
# =====================================================
#
# LoginView (step 1: account auth -> returns profiles) and the profile
# selection / teacher-context / PIN views all live in accounts/auth_flow.py.
# Import them in urls.py. RefreshView below is unchanged.


# =====================================================
# EMAIL VERIFICATION
# =====================================================

class VerifyEmailView(APIView):
    permission_classes = [AllowAny]

    def _get_frontend_base_url(self, request):
        """Where to send the browser after verifying — the FRONTEND host.

        Reads the Django setting, not os.getenv. settings_dev.py already sets
        FRONTEND_BASE_URL = "https://dev.shikshacom.com", but this used to call
        os.getenv("FRONTEND_BASE_URL", "https://shikshacom.com") which ignores
        the setting entirely: unless the OS env var happened to be exported on
        the droplet, a DEV signup's verification link bounced the user into
        PRODUCTION. settings_base still honours the env var, so deployments that
        do set it are unaffected.
        """
        return getattr(settings, "FRONTEND_BASE_URL", None) or "https://www.shikshacom.com"

    def get(self, request):
        token_value = request.query_params.get("token")
        frontend_url = self._get_frontend_base_url(request)

        if not token_value:
            return redirect(f"{frontend_url}/email-verified?status=failed")

        try:
            token = EmailVerificationToken.objects.select_related("user").get(
                token=token_value,
                expires_at__gt=timezone.now(),
            )
        except EmailVerificationToken.DoesNotExist:
            log_auth_event(request, AuthEvent.EVENT_VERIFY_EMAIL_FAILED)
            return redirect(f"{frontend_url}/email-verified?status=failed")

        user = token.user

        if not user.is_verified:
            user.is_verified = True
            user.verified_at = timezone.now()
            user.save(update_fields=["is_verified", "verified_at"])

        token.delete()

        log_auth_event(
            request,
            AuthEvent.EVENT_VERIFY_EMAIL_SUCCESS,
            user=user,
        )

        # ── Auto-login (account-model simplification, Phase 1) ─────────────
        # They proved control of the mailbox, so make the click land them
        # signed in rather than at a login form. This removes two screens from
        # every signup and weakens nothing: `is_verified` is still required,
        # the token is single-use and already deleted above, and 24h-expiring.
        #
        # `?context=` tells the frontend where to send them. It is a HINT, not
        # authority — the session cookie is what actually authenticates, and
        # the page must still work if the cookie never arrives. That is not
        # hypothetical: corporate mail scanners and link prefetchers fetch this
        # URL, which consumes the token and sets the cookie on a machine that
        # is not the user's. In that case the person lands verified but
        # anonymous, and /email-verified must show a normal "sign in" path.
        try:
            # Local import, matching how this module already reaches for
            # build_tokens / set_auth_cookies elsewhere.
            from .auth_flow import issue_login_session, set_auth_cookies

            body, refresh = issue_login_session(user, request)
            response = redirect(
                f"{frontend_url}/email-verified"
                f"?status=success&context={body['context']}"
            )
            return set_auth_cookies(response, refresh)
        except Exception as e:
            # Verification itself has already succeeded and been committed.
            # Never let a session-minting problem turn that into a failure the
            # user has to retry with a token that no longer exists.
            logger.error(f"Auto-login after verification failed for {user.email}: {e}")
            return redirect(f"{frontend_url}/email-verified?status=success")


# =====================================================
# Resend verification email
# =====================================================

class ResendVerificationEmailView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ResendVerificationRateThrottle]

    def _get_api_base_url(self, request):
        return _api_base_url(request)

    def post(self, request):
        email = request.data.get("email", "").strip().lower()

        user = User.objects.filter(email=email).first()
        if not user:
            raise ValidationError("User not found.")

        if user.is_verified:
            raise ValidationError("Email already verified.")

        EmailVerificationToken.objects.filter(user=user).delete()

        token = EmailVerificationToken.generate(user)

        base_url = self._get_api_base_url(request)
        verify_link = (
            f"{base_url}/api/accounts/verify-email/?token={token.token}"
        )

        html = f"""
        <h2>Verify your email</h2>
        <p>Click below:</p>
        <a href="{verify_link}" style="padding:10px 15px;background:#2563eb;color:white;text-decoration:none;border-radius:5px;">
            Verify Email
        </a>
        """

        try:
            send_gmail(
                to=user.email,
                subject="Verify your email",
                message_text=f"Click to verify:\n{verify_link}",
                html=html,
            )
        except Exception as e:
            logger.error(f"Failed to resend verification email to {user.email}: {e}")
            raise ValidationError("Failed to send verification email. Please try again later.")

        log_auth_event(
            request,
            AuthEvent.EVENT_RESEND_VERIFICATION,
            user=user,
        )

        return Response({"detail": "Verification email resent."})


# =====================================================
# Request teacher role
# =====================================================

class RequestTeacherRoleView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def post(self, request):
        user = request.user

        if user.has_role(Role.TEACHER):
            raise ValidationError("You are already a teacher.")

        teacher_role = Role.objects.get(name=Role.TEACHER)

        if UserRole.objects.filter(user=user, role=teacher_role).exists():
            raise ValidationError("Teacher role already requested.")

        UserRole.objects.create(
            user=user,
            role=teacher_role,
            is_active=False,
        )

        return Response(
            {"detail": "Teacher role request submitted."},
            status=status.HTTP_201_CREATED,
        )


# =====================================================
# Approve teacher role (Superuser Works Here)
# =====================================================

class ApproveTeacherRoleView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request):
        user_id = request.data.get("user_id")
        if not user_id:
            raise ValidationError("user_id is required.")

        teacher_role = Role.objects.get(name=Role.TEACHER)

        try:
            user_role = UserRole.objects.get(
                user__id=user_id,
                role=teacher_role,
                is_active=False,
            )
        except UserRole.DoesNotExist:
            raise ValidationError("No pending teacher request found.")

        user_role.approve(admin_user=request.user)

        return Response(
            {"detail": "Teacher role approved."},
            status=status.HTTP_200_OK,
        )


# =====================================================
# Form fillup (revamped)
# =====================================================

class FormFillupView(APIView):
    permission_classes = [IsAuthenticated, IsEmailVerified]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def _is_teacher(self, user):
        """Serve the teacher form to anyone who HAS a teacher identity, not just
        an approved one.

        This used to be `"TEACHER" in user.get_active_roles()`, and
        get_active_roles() filters is_active=True. A faculty applicant's TEACHER
        role is created is_active=False and only flipped on approval, so a
        pending applicant was served the LEARNER form — which has no
        signed_agreement field. That made the signed agreement impossible to
        supply: this endpoint gave them the wrong form, and the teacher-app
        editor that does handle it sits behind teacher context, which returns
        403 not_approved until the track is live. So the one document the
        signup flow promises they'll upload "right after you verify your email"
        had nowhere to go, while admins were asked to approve on the strength
        of it.

        Presence of a TeacherProfile is the right test: it means they applied.
        Approval still gates everything else (teacher context, dashboards) —
        this only decides which form to render and write.
        """
        return getattr(user, "teacher_profile", None) is not None

    def get(self, request):
        user = request.user
        is_teacher = self._is_teacher(user)

        if is_teacher:
            # The teacher form's personal fields live on the SELF profile —
            # the same place TeacherFormFillupSerializer.update() writes.
            # Reading the ACTIVE profile here pre-filled a child's personal
            # data into the teacher application when a child profile was
            # selected, and submitting then copied it onto the SELF profile.
            profile = user.default_learner_profile() or _profile_target(request)
            tp = getattr(user, "teacher_profile", None)

            data = {
                "form_type": "teacher",
                "email": user.email,
                "username": user.username,

                # Personal info (from Profile)
                "first_name": profile.first_name or "",
                "last_name": profile.last_name or "",
                "phone": profile.phone or "",
                "gender": profile.gender or "",
                "date_of_birth": profile.date_of_birth,
                "profile_photo": profile.profile_photo.url if profile.profile_photo else None,

                # Address (from Profile)
                "state": profile.state or "",
                "district": profile.district or "",
                "city_town": profile.city_town or "",
                "pin_code": profile.pin_code or "",

                # Educational Qualifications
                "highest_degree": tp.highest_degree if tp else "",
                "field_of_study": tp.field_of_study if tp else "",
                "year_of_completion": tp.year_of_completion if tp else None,
                "teaching_certifications": tp.teaching_certifications if tp else [],
                "qualification_certificate": (
                    tp.qualification_certificate.url
                    if tp and tp.qualification_certificate else None
                ),

                # Teaching Experience
                "experience_range": tp.experience_range if tp else "",
                "employment_status": tp.employment_status if tp else "",
                "currently_employed": tp.currently_employed if tp else False,
                "current_institution": tp.current_institution if tp else "",
                "current_position": tp.current_position if tp else "",

                # Verification Documents
                "govt_id_type": tp.govt_id_type if tp else "",
                "id_number": tp.id_number if tp else "",
                "id_proof_front": (
                    tp.id_proof_front.url if tp and tp.id_proof_front else None
                ),
                "id_proof_back": (
                    tp.id_proof_back.url if tp and tp.id_proof_back else None
                ),
                "signed_agreement": (
                    tp.signed_agreement.url if tp and tp.signed_agreement else None
                ),

                # Course Applications
                "course_applications": [
                    {
                        "id": ca.id,
                        "subject": ca.subject,
                        "boards": ca.boards,
                        "classes": ca.classes,
                        "streams": ca.streams,
                    }
                    for ca in (tp.course_applications.all() if tp else [])
                ],

                # Skill Applications
                "skill_applications": [
                    {
                        "id": sa.id,
                        "skill_name": sa.skill_name,
                        "skill_description": sa.skill_description,
                        "skill_related_subject": sa.skill_related_subject,
                        "skill_supporting_file": (
                            sa.supporting_file.url
                            if sa.supporting_file else None
                        ),
                    }
                    for sa in (tp.skill_applications.all() if tp else [])
                ],

            }
        else:
            profile = _profile_target(request)
            data = {
                "form_type": "student",
                "email": user.email,
                "username": user.username,

                # Personal info
                "first_name": profile.first_name or "",
                "last_name": profile.last_name or "",
                "phone": profile.phone or "",
                "gender": profile.gender or "",
                "date_of_birth": profile.date_of_birth,
                "profile_photo": profile.profile_photo.url if profile.profile_photo else None,

                # Address
                "state": profile.state or "",
                "district": profile.district or "",
                "city_town": profile.city_town or "",
                "pin_code": profile.pin_code or "",

                # Parent/Guardian
                "father_name": profile.father_name or "",
                "father_phone": profile.father_phone or "",
                "mother_name": profile.mother_name or "",
                "mother_phone": profile.mother_phone or "",
                "guardian_name": profile.guardian_name or "",
                "guardian_phone": profile.guardian_phone or "",
                "parent_guardian_email": profile.parent_guardian_email or "",

                # Academic Info
                "currently_studying": profile.currently_studying or "",
                "current_class": profile.current_class or "",
                "stream": profile.stream or "",
                "board": profile.board or "",
                "board_other": profile.board_other or "",
                "school_name": profile.school_name or "",
                "academic_year": profile.academic_year or "",
                "highest_education": profile.highest_education or "",
                "reason_not_studying": profile.reason_not_studying or "",
            }

        return Response(data)

    def put(self, request):
        user = request.user
        is_teacher = self._is_teacher(user)

        if is_teacher:
            serializer = TeacherFormFillupSerializer(
                data=request.data, context={"request": request}
            )
            serializer.is_valid(raise_exception=True)
            serializer.update(user, serializer.validated_data)
        else:
            profile = _profile_target(request)
            serializer = StudentFormFillupSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            serializer.update(profile, serializer.validated_data)

        return Response({"detail": "Profile updated successfully."})


# =====================================================
# TEACHER PROFILE API
# =====================================================

class TeacherProfileView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    PROFILE_FIELDS = {
        "first_name", "last_name", "phone", "gender", "date_of_birth",
        "state", "district", "city_town", "pin_code",
    }
    TEACHER_FIELDS = {
        "bio", "highest_degree", "field_of_study", "year_of_completion",
        "teaching_certifications",
        "experience_range", "employment_status", "currently_employed",
        "current_institution", "current_position",
        "govt_id_type", "id_number",
    }
    TEACHER_FILE_FIELDS = {
        "qualification_certificate", "id_proof_front", "id_proof_back",
        # Was missing here: the loop below never wrote the uploaded file onto
        # `tp`, so a faculty member uploading their signed agreement from this
        # dashboard screen got `signed_agreement_version` set (by the block
        # further down) but the FILE itself silently discarded — a version
        # binding with no actual signed document behind it.
        "signed_agreement",
    }

    # The "Verification documents" section of FacultyProfile.jsx, which that
    # screen renders read-only once `teacherInfo.tracks.academy === "approved"`
    # (its `docsLocked`). That rule was UI-ONLY: this endpoint's sole gate was
    # `has_role("TEACHER")`, so an approved faculty member could PATCH new
    # credentials straight over the ones an admin had already vetted — with a
    # curl, or simply by keeping a tab open from before their approval landed.
    # The whole point of the control is that approved credentials cannot be
    # silently swapped, so it has to be enforced here as well as drawn there.
    #
    # Gate is `academy_status`, NOT `is_approved`: the latter means "approved
    # on ANY track" and the Skill track auto-approves at signup, which would
    # lock an unvetted guest expert out of ever completing a faculty
    # application. Same reasoning as FacultyProfile.jsx's own comment.
    LOCKED_ONCE_APPROVED = TEACHER_FILE_FIELDS | {"govt_id_type", "id_number"}

    # Model `choices` and `max_length` are NOT enforced by .save() — only by
    # full_clean() or a serializer, neither of which this view uses. Its
    # StudentProfileView sibling validates; this one used to `setattr` raw, so
    # {"gender": "xyz"} was written straight through and
    # {"date_of_birth": "31/12/1990"} reached save() and 500'd.
    PROFILE_CHOICE_FIELDS = {"gender": "GENDER_CHOICES"}
    TEACHER_CHOICE_FIELDS = {
        "highest_degree":    "HIGHEST_DEGREE_CHOICES",
        "experience_range":  "EXPERIENCE_CHOICES",
        "employment_status": "EMPLOYMENT_STATUS_CHOICES",
        "govt_id_type":      "GOVT_ID_TYPE_CHOICES",
    }

    @staticmethod
    def _validated(model, field, value, choice_map, errors):
        """Choice / length / date check for one field. Returns (ok, value)."""
        if field == "date_of_birth":
            from datetime import date
            try:
                y, m, d = (int(x) for x in str(value).split("-"))
                return True, date(y, m, d)
            except Exception:
                errors[field] = "Use YYYY-MM-DD."
                return False, None

        if field in choice_map:
            value = value.strip() if isinstance(value, str) else value
            allowed = {c[0] for c in getattr(model, choice_map[field])}
            if value and value not in allowed:
                errors[field] = "Invalid choice."
                return False, None
            return True, value

        if isinstance(value, str):
            max_len = model._meta.get_field(field).max_length
            if max_len and len(value) > max_len:
                errors[field] = f"Max {max_len} characters."
                return False, None

        return True, value

    def patch(self, request):
        user = request.user

        # Only actual teachers may touch the teacher profile. Without this
        # check, get_or_create below would SPAWN a teacher identity on any
        # student account that calls the endpoint (which then changes the
        # login flow into the profile picker with a phantom teacher tile).
        if not user.has_role("TEACHER"):
            raise PermissionDenied("Only teachers can edit the teacher profile.")

        # Teacher personal data lives on the account's DEFAULT (SELF) learner
        # profile — same convention as TeacherFormFillupSerializer.update().
        # Using the ACTIVE profile here would let a teacher browsing in a
        # child's learner context overwrite that child's name/phone/photo.
        profile = user.default_learner_profile()
        if profile is None:
            raise ValidationError("Account has no learner profile to store personal data on.")
        tp, _ = TeacherProfile.objects.get_or_create(user=user)

        data = request.data

        # Compliance lock — see LOCKED_ONCE_APPROVED above. Rejected outright
        # rather than silently ignored: a save that reports success while
        # dropping the file the teacher just picked is how you end up with a
        # profile everyone believes was updated.
        if tp.academy_status == TeacherProfile.TRACK_APPROVED:
            attempted = sorted(
                (self.LOCKED_ONCE_APPROVED & set(data.keys()))
                | (self.LOCKED_ONCE_APPROVED & set(request.FILES.keys()))
            )
            if attempted:
                raise PermissionDenied(
                    "Your verification documents are locked because your Academy "
                    "application is approved. Contact the admin team to change "
                    f"them ({', '.join(attempted)})."
                )

        errors = {}

        for field in self.PROFILE_FIELDS:
            if field in data:
                value = data[field]
                if field == "date_of_birth" and value in ("", None):
                    continue
                ok, value = self._validated(
                    LearnerProfile, field, value, self.PROFILE_CHOICE_FIELDS, errors)
                if not ok:
                    continue
                setattr(profile, field, value)

        photo_file = request.FILES.get("profile_photo") or request.FILES.get("photo")
        if photo_file:
            profile.profile_photo = photo_file
            profile.avatar_image = photo_file
            # "" not None: avatar_emoji is CharField(blank=True) with no
            # null=True, so None is a NOT NULL violation on save() — i.e. every
            # photo upload from this screen was one IntegrityError away. Every
            # other write site (auth_flow.apply_profile_edits) already uses "".
            profile.avatar_emoji = ""

        for field in self.TEACHER_FIELDS:
            if field in data:
                value = data[field]
                if field == "year_of_completion":
                    if value in ("", None):
                        continue
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        errors[field] = "Enter a year, e.g. 2018."
                        continue
                    if not (1900 <= value <= timezone.now().year + 10):
                        errors[field] = "Enter a realistic year."
                        continue
                elif field == "currently_employed":
                    value = str(value).lower() in ("true", "1", "yes")
                elif field == "teaching_certifications":
                    # JSONField: multipart sends it as a JSON string (see
                    # FacultyProfile.jsx's FormData branch), JSON bodies send a
                    # real list. Anything else would persist and then break
                    # every reader that iterates it.
                    if isinstance(value, str):
                        try:
                            value = json.loads(value or "[]")
                        except ValueError:
                            errors[field] = "Expected a list of certifications."
                            continue
                    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
                        errors[field] = "Expected a list of certifications."
                        continue
                else:
                    ok, value = self._validated(
                        TeacherProfile, field, value, self.TEACHER_CHOICE_FIELDS, errors)
                    if not ok:
                        continue
                setattr(tp, field, value)

        # One 400 carrying every field's message, raised BEFORE either object
        # is written — a partial save across two models is much harder to
        # reason about than a rejected request.
        if errors:
            raise ValidationError(errors)

        profile.save()

        for field in self.TEACHER_FILE_FIELDS:
            if field in request.FILES:
                setattr(tp, field, request.FILES[field])

        # Bind the teacher to the CURRENT faculty-agreement version at the moment
        # they upload their signed copy, so later edits to the letter never
        # change what they agreed to. Also stamps the signature audit trail.
        if "signed_agreement" in request.FILES:
            signer_name = f"{profile.first_name} {profile.last_name}".strip()
            tp.record_agreement_signature(request=request, signer_name=signer_name)

        tp.save()

        return self.get(request)

    def get(self, request):
        user = request.user
        # Read from the SELF profile — mirrors patch() above. In a child's
        # learner context this view must still show the TEACHER's own name
        # and photo, not the child's.
        profile = user.default_learner_profile() or _profile_target(request)
        tp = getattr(user, "teacher_profile", None)

        # Active courses & subjects via TeachingAssignment
        from courses.models import TeachingAssignment
        assignments = TeachingAssignment.objects.filter(
            teacher=user, is_active=True,
        ).select_related("subject__course")

        active_courses = {}
        subjects = []
        for a in assignments:
            course = a.subject.course
            course_key = str(course.id)
            if course_key not in active_courses:
                active_courses[course_key] = {
                    "id": str(course.id),
                    "title": str(course),
                    "subjects": [],
                }
            active_courses[course_key]["subjects"].append(a.subject.name)

            subjects.append({
                "name": a.subject.name,
                "course": str(course),
            })

        photo_url = None
        if profile.profile_photo:
            photo_url = request.build_absolute_uri(profile.profile_photo.url)

        data = {
            "name": f"{profile.first_name} {profile.last_name}".strip(),
            "gender": profile.gender or "",
            "photo": photo_url,
            # These five, plus the four below, mirror everything `patch()`
            # above accepts in PROFILE_FIELDS. They were missing here even
            # though StudentProfileView's sibling GET already returns its own
            # full PATCH-able set — an editor built against this response
            # would see blank inputs for a name/phone/dob/address that are
            # NOT actually blank, and saving would silently wipe them.
            "first_name": profile.first_name or "",
            "last_name": profile.last_name or "",
            "phone": profile.phone or "",
            "date_of_birth": profile.date_of_birth,
            "state": profile.state or "",
            "district": profile.district or "",
            "city_town": profile.city_town or "",
            "pin_code": profile.pin_code or "",
            "bio": tp.bio if tp else "",
            "highest_degree": tp.get_highest_degree_display() if tp and tp.highest_degree else "",
            "field_of_study": tp.field_of_study if tp else "",
            "teaching_certifications": tp.teaching_certifications if tp else [],
            "experience_range": tp.get_experience_range_display() if tp and tp.experience_range else "",
            "employment_status": tp.get_employment_status_display() if tp and tp.employment_status else "",
            "rating": float(tp.rating) if tp and tp.rating else None,
            "is_approved": tp.is_approved if tp else False,
            "active_courses": list(active_courses.values()),
            "subjects": subjects,
            "course_applications": [
                {
                    "subject": ca.get_subject_display(),
                    "boards": ca.boards,
                    "classes": ca.classes,
                    "streams": ca.streams,
                }
                for ca in (tp.course_applications.all() if tp else [])
            ],
            "skill_applications": [
                {
                    "skill_name": sa.skill_name,
                    "skill_description": sa.skill_description,
                    "skill_related_subject": sa.get_skill_related_subject_display(),
                }
                for sa in (tp.skill_applications.all() if tp else [])
            ],
        }

        return Response(data)


class StudentProfileView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    PROFILE_FIELDS = {
        "first_name", "last_name", "phone", "gender", "date_of_birth",
        "state", "district", "city_town", "pin_code",
        "father_name", "father_phone",
        "mother_name", "mother_phone",
        "guardian_name", "guardian_phone", "parent_guardian_email",
        "currently_studying", "current_class", "stream", "board", "board_other",
        "school_name", "academic_year",
        "highest_education", "reason_not_studying",
    }

    # Model `choices` are NOT enforced by .save() — only by full_clean() or
    # forms/serializers. Validate here so garbage values can't be written.
    CHOICE_FIELDS = {
        "gender": "GENDER_CHOICES",
        "currently_studying": "CURRENTLY_STUDYING_CHOICES",
        "current_class": "CLASS_CHOICES",
        "stream": "STREAM_CHOICES",
        "board": "BOARD_CHOICES",
        "highest_education": "HIGHEST_EDUCATION_CHOICES",
    }

    def patch(self, request):
        profile = _profile_target(request)
        data = request.data

        errors = {}
        for field in self.PROFILE_FIELDS:
            if field not in data:
                continue
            value = data[field]

            if field == "date_of_birth":
                if value in ("", None):
                    continue
                from datetime import date
                try:
                    y, m, d = (int(x) for x in str(value).split("-"))
                    value = date(y, m, d)
                except Exception:
                    errors[field] = "Use YYYY-MM-DD."
                    continue

            elif field in self.CHOICE_FIELDS:
                value = (value or "").strip() if isinstance(value, str) else value
                allowed = {
                    c[0] for c in getattr(LearnerProfile, self.CHOICE_FIELDS[field])
                }
                if value and value not in allowed:
                    errors[field] = "Invalid choice."
                    continue

            elif isinstance(value, str):
                max_len = LearnerProfile._meta.get_field(field).max_length
                if max_len and len(value) > max_len:
                    errors[field] = f"Max {max_len} characters."
                    continue

            setattr(profile, field, value)

        if errors:
            raise ValidationError(errors)

        if "profile_photo" in request.FILES:
            profile.profile_photo = request.FILES["profile_photo"]

        profile.save()
        return self.get(request)

    def get(self, request):
        user = request.user
        profile = _profile_target(request)

        data = {
            "name": f"{profile.first_name} {profile.last_name}".strip(),
            "email": user.email,
            "username": user.username,
            "student_id": profile.student_id,
            "photo": profile.profile_photo.url if profile.profile_photo else None,

            "first_name": profile.first_name or "",
            "last_name": profile.last_name or "",
            "phone": profile.phone or "",
            "gender": profile.gender or "",
            "date_of_birth": profile.date_of_birth,

            "state": profile.state or "",
            "district": profile.district or "",
            "city_town": profile.city_town or "",
            "pin_code": profile.pin_code or "",

            "father_name": profile.father_name or "",
            "father_phone": profile.father_phone or "",
            "mother_name": profile.mother_name or "",
            "mother_phone": profile.mother_phone or "",
            "guardian_name": profile.guardian_name or "",
            "guardian_phone": profile.guardian_phone or "",
            "parent_guardian_email": profile.parent_guardian_email or "",

            "currently_studying": profile.currently_studying or "",
            "current_class": profile.current_class or "",
            "stream": profile.stream or "",
            "board": profile.board or "",
            "board_other": profile.board_other or "",
            "school_name": profile.school_name or "",
            "academic_year": profile.academic_year or "",
            "highest_education": profile.highest_education or "",
            "reason_not_studying": profile.reason_not_studying or "",
        }

        return Response(data)


# =====================================================
# STATES & DISTRICTS API
# =====================================================

class StatesListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        """Return list of all Indian states/UTs."""
        states = [{"name": s["name"]} for s in STATES_WITH_DISTRICTS]
        return Response(states)


class DistrictsListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, state_name):
        """Return districts for a given state."""
        for s in STATES_WITH_DISTRICTS:
            if s["name"].lower() == state_name.lower():
                return Response(s["districts"])
        return Response([], status=status.HTTP_404_NOT_FOUND)


# =====================================================
# LOGOUT
# =====================================================

class LogoutView(APIView):
    """Sign out of this device.

    Clearing the cookies is not enough on its own: the refresh token stays
    valid for REFRESH_TOKEN_LIFETIME (7 days), so anything that captured it
    before logout could mint fresh access tokens long afterwards. So logout
    also closes the UserSession and blacklists the token — the same teardown
    "Revoke" performs in Settings → Sessions & devices, because that is what
    logging out is.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .auth_flow import session_id_for
        from .models import UserSession
        from .revocation import mark_revoked

        response = Response({"detail": "Logged out."})

        sid = session_id_for(request)
        if sid:
            UserSession.objects.filter(
                id=sid, user=request.user, revoked_at__isnull=True
            ).update(revoked_at=timezone.now())
            mark_revoked(sid)

        # Blacklist the presented refresh token directly — no need for the
        # decode-every-token sweep revoke_sessions() does, since the token we
        # want is right here in the cookie.
        raw_refresh = request.COOKIES.get("refresh")
        if raw_refresh:
            try:
                RefreshToken(raw_refresh).blacklist()
            except TokenError:
                pass  # expired / already blacklisted — nothing left to revoke

        response.delete_cookie("access", domain=settings.COOKIE_DOMAIN)
        response.delete_cookie("refresh", domain=settings.COOKIE_DOMAIN)

        return response


# =====================================================
# Profile complete permission — removed 2026-09-06
# =====================================================
#
# `IsProfileComplete` lived here and was attached to ZERO views. Its frontend
# counterparts (`RequireProfileComplete`, `ProfileFillupModal`, and the
# `FORM_FILLUP_ENABLED` switch that disabled them) were likewise shipped
# switched off. A complete enforcement system existed and enforced nothing,
# which meant nobody reading the code could tell whether it was dead or
# pending.
#
# It is dead. Profile detail is now asked for at the moment it is needed —
# phone at enrolment, ID at a teacher application — never as a wall in front
# of the product.
#
# `LearnerProfile.is_complete` and `/me/`'s `profile_complete` REMAIN. They are
# a signal for nudges, which is the only thing they ever actually did.
# `ExpertProfile.refresh_listing` is a different system entirely and is
# untouched: an incomplete expert genuinely should not appear in a public
# directory.


# =====================================================
# REFRESH TOKEN
# =====================================================

class RefreshView(APIView):
    """
    Rotate the refresh token while preserving ALL JWT context claims
    (`context`, `active_profile`, `active_track`) that drive the
    multi-profile / multi-track login flow.

    FIX: the previous implementation preserved `context` and
    `active_profile` but silently dropped `active_track` on every
    rotation. A BOTH-teacher working the Skill Dev side would revert to
    the Academy dashboard within an hour (the access-token lifetime) —
    `/me/` started reporting active_track=None, and DashboardEntry
    routed on that stale claim.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        from .auth_flow import build_tokens, set_auth_cookies, CTX_ACCOUNT
        from .device import touch_session
        from accounts.models import LearnerProfile, UserSession

        refresh_token = request.COOKIES.get("refresh")

        if not refresh_token:
            return Response(status=status.HTTP_401_UNAUTHORIZED)

        try:
            old_token = RefreshToken(refresh_token)
            # is_active=True: without this, a deactivated account could keep
            # refreshing indefinitely (this view mints a brand-new token
            # pair, so the account never needed to re-authenticate) — the
            # same check CookieJWTAuthentication and the WS auth middleware
            # both already enforce.
            user = User.objects.get(id=old_token["user_id"], is_active=True)

            # --- Preserve context claims from the expiring token ---
            context = old_token.get("context") or CTX_ACCOUNT
            old_profile_id = old_token.get("active_profile")
            active_track = old_token.get("active_track")   # ← preserved now
            sid = old_token.get("sid")                     # UserSession this browser is

            # A revoked session must not be able to renew itself. The old token
            # is also blacklisted at revoke time, but that only covers tokens
            # outstanding *then* — this check is what stops a token minted after
            # the blacklist sweep (i.e. a rotation racing the revoke) from
            # extending a session the user just killed.
            if sid and not touch_session(sid, request):
                # Tokens predating this feature carry no sid at all and must
                # keep working, so only a *known but not-live* sid is fatal.
                if UserSession.objects.filter(id=sid).exists():
                    return Response(
                        {"detail": "This session was signed out."},
                        status=status.HTTP_401_UNAUTHORIZED,
                    )

            profile = None
            if old_profile_id:
                profile = (
                    LearnerProfile.objects
                    .filter(id=old_profile_id, account=user, is_active=True)
                    .first()
                )

            new_refresh = build_tokens(
                user,
                context=context,
                profile=profile,
                active_track=active_track,                  # ← preserved now
                sid=sid,
            )
            response = set_auth_cookies(Response({"detail": "refreshed"}), new_refresh)

            # Blacklist the OLD refresh token so it can't be replayed after
            # rotation (e.g. if it leaked before this request). `build_tokens`
            # mints an entirely new token rather than rotating this one in
            # place, so nothing does this automatically — SIMPLE_JWT's
            # BLACKLIST_AFTER_ROTATION only fires inside simplejwt's own
            # TokenRefreshView, which this custom view doesn't use.
            try:
                old_token.blacklist()
            except TokenError:
                pass  # already blacklisted / no outstanding record — fine

            return response

        except (TokenError, User.DoesNotExist):
            return Response(status=status.HTTP_401_UNAUTHORIZED)


# =====================================================
# TEACHER LIST (for private session request form)
# =====================================================

class TeacherListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        # academy_status, NOT is_approved. is_approved means "approved on ANY
        # track" and the Skill track auto-approves at signup with no review,
        # so filtering on it listed every self-registered guest expert here as
        # bookable school faculty — complete with subject and qualification.
        # That was both false credentialing and a dead end: the private-session
        # request re-validates against TeachingAssignment and 400s for them.
        # Skill experts remain reachable through Skill Dev's own Explore
        # Experts surface, and remain DM-able (see chat.services
        # .teacher_is_public_faculty, which stays deliberately wider).
        qs = TeacherProfile.objects.filter(
            academy_status=TeacherProfile.TRACK_APPROVED,
            user__user_roles__role__name="TEACHER",
            user__user_roles__is_active=True,
        ).select_related("user").distinct()

        subject = request.query_params.get("subject", "").strip()
        if subject:
            qs = qs.filter(subject_specialization__icontains=subject)

        data = []
        for tp in qs:
            profile = default_learner(tp.user)
            name = ""
            if profile:
                if profile.first_name:
                    name = f"{profile.first_name} {profile.last_name}".strip()
                elif profile.full_name:
                    name = profile.full_name
            if not name:
                name = tp.user.get_full_name() or tp.user.username

            avatar = profile.avatar_value() if profile else None
            if avatar and isinstance(avatar, str) and avatar.startswith("/"):
                avatar = request.build_absolute_uri(avatar)

            data.append({
                "id": str(tp.user.id),
                "name": name,
                "subject": tp.subject_specialization or tp.subject or "",
                "qualification": tp.qualification or "",
                "rating": float(tp.rating) if tp.rating else None,
                "avatar": avatar,
            })

        return Response(data)


# =====================================================
# Teacher public profile detail
# =====================================================

class TeacherPublicProfileView(APIView):
    """Public (student-visible) subset of a teacher's profile."""
    permission_classes = [IsAuthenticated]

    def get(self, request, user_id):
        try:
            tp = (
                TeacherProfile.objects
                .select_related("user")
                .prefetch_related("course_applications", "skill_applications")
                .get(
                    # Matches TeacherListView — this is the detail page for
                    # that directory, so an unvetted guest expert must not be
                    # reachable here either (it exposes degree, experience and
                    # employment status). See that view for the full reasoning.
                    user__id=user_id,
                    academy_status=TeacherProfile.TRACK_APPROVED,
                    user__user_roles__role__name="TEACHER",
                    user__user_roles__is_active=True,
                )
            )
        except TeacherProfile.DoesNotExist:
            return Response({"detail": "Teacher not found"}, status=status.HTTP_404_NOT_FOUND)

        profile = default_learner(tp.user)

        name = ""
        if profile:
            if profile.first_name:
                name = f"{profile.first_name} {profile.last_name}".strip()
            elif profile.full_name:
                name = profile.full_name
        if not name:
            name = tp.user.get_full_name() or tp.user.username

        degree_label = dict(TeacherProfile.HIGHEST_DEGREE_CHOICES).get(
            tp.highest_degree, ""
        )
        experience_label = dict(TeacherProfile.EXPERIENCE_CHOICES).get(
            tp.experience_range, ""
        )
        employment_label = dict(TeacherProfile.EMPLOYMENT_STATUS_CHOICES).get(
            tp.employment_status, ""
        )
        subject_map = dict(TeacherProfile.SUBJECT_CHOICES)
        board_map = dict(TeacherProfile.BOARD_CHOICES)
        class_map = dict(TeacherProfile.CLASS_CHOICES)
        stream_map = dict(TeacherProfile.STREAM_CHOICES)

        courses = [
            {
                "subject": subject_map.get(c.subject, c.subject),
                "boards": [board_map.get(b, b) for b in (c.boards or [])],
                "classes": [class_map.get(cls, cls) for cls in (c.classes or [])],
                "streams": [stream_map.get(s, s) for s in (c.streams or [])],
            }
            for c in tp.course_applications.all()
        ]

        skills = [
            {
                "name": s.skill_name,
                "description": s.skill_description,
                "related_subject": subject_map.get(s.skill_related_subject, s.skill_related_subject),
            }
            for s in tp.skill_applications.all()
        ]

        avatar = profile.avatar_value() if profile else None
        if avatar and isinstance(avatar, str) and avatar.startswith("/"):
            avatar = request.build_absolute_uri(avatar)

        data = {
            "id": str(tp.user.id),
            "name": name,
            "avatar": avatar,
            "subject": subject_map.get(tp.subject, tp.subject) or tp.subject_specialization or "",
            "qualification": tp.qualification or "",
            "bio": tp.bio or "",
            "rating": float(tp.rating) if tp.rating else None,

            "education": {
                "highest_degree": degree_label,
                "field_of_study": tp.field_of_study or "",
                "year_of_completion": tp.year_of_completion,
                "certifications": tp.teaching_certifications or [],
            },
            "experience": {
                "range": experience_label,
                "employment_status": employment_label,
                "currently_employed": tp.currently_employed,
                "current_institution": tp.current_institution or "",
                "current_position": tp.current_position or "",
                "previous_institution": tp.previous_institution or "",
                "years": tp.teaching_experience_years,
            },
            "courses": courses,
            "skills": skills,
        }
        return Response(data)


# =====================================================
# CHANGE PASSWORD
# =====================================================

class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user
        old_password = serializer.validated_data["old_password"]
        new_password = serializer.validated_data["new_password"]

        if not user.check_password(old_password):
            raise ValidationError({"old_password": "Old password is incorrect."})

        user.set_password(new_password)
        user.save()

        # A password change must end every OTHER session immediately — a
        # stolen access/refresh token pair shouldn't keep working just because
        # its access cookie hasn't expired yet. Keeps the caller's own current
        # session alive (they just proved they know the new password).
        from .auth_flow import session_id_for
        from .revocation import revoke_sessions
        current_sid = session_id_for(request)
        others = (
            user.sessions.filter(revoked_at__isnull=True).exclude(id=current_sid)
            if current_sid else
            user.sessions.filter(revoked_at__isnull=True)
        )
        revoke_sessions(user, list(others))

        return Response({"detail": "Password changed successfully."})


# =====================================================
# PASSWORD RESET (code-based, unauthenticated)
# =====================================================

class PasswordResetRequestView(APIView):
    """POST { email } → always 200. Emails a 6-digit code if the account exists."""
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRequestRateThrottle]

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().lower()

        # Never reveal whether the email exists.
        generic = Response({"detail": "If an account exists for that email, a code has been sent."})

        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            return generic

        _, raw_code = PasswordResetCode.issue(user)
        try:
            send_gmail(
                to=user.email,
                subject="Your ShikshaCom password reset code",
                message_text=(
                    f"Your password reset code is {raw_code}.\n\n"
                    "It expires in 15 minutes. If you didn't request this, ignore this email."
                ),
            )
        except Exception as e:
            # Don't leak transport errors to the client; the code is already
            # stored — but a silent `pass` here means a Resend outage looks
            # identical to success, with zero trace it didn't send.
            logger.error(f"Failed to send password reset email to {user.email}: {e}")
        return generic


class PasswordResetVerifyView(APIView):
    """POST { email, code } → { ticket }. Validates the code, issues a one-time ticket."""
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetVerifyRateThrottle]

    def post(self, request):
        serializer = PasswordResetVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().lower()
        code = serializer.validated_data["code"].strip()

        invalid = ValidationError({"code": "Invalid or expired code."})

        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            raise invalid

        rec = (
            PasswordResetCode.objects
            .filter(user=user, used=False)
            .order_by("-created_at")
            .first()
        )
        if rec is None or rec.is_expired():
            raise invalid
        if rec.attempts >= PasswordResetCode.MAX_ATTEMPTS:
            rec.used = True
            rec.save(update_fields=["used"])
            raise ValidationError({"code": "Too many attempts. Request a new code."})

        if not rec.check_code(code):
            rec.attempts += 1
            rec.save(update_fields=["attempts"])
            raise invalid

        rec.ticket = uuid.uuid4()
        rec.save(update_fields=["ticket"])
        return Response({"ticket": str(rec.ticket)})


class PasswordResetConfirmView(APIView):
    """POST { email, ticket, new_password } → 200. Sets the new password, burns the code."""
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().lower()
        ticket = serializer.validated_data["ticket"]
        new_password = serializer.validated_data["new_password"]

        try:
            user = User.objects.get(email__iexact=email)
            rec = PasswordResetCode.objects.get(user=user, ticket=ticket, used=False)
        except (User.DoesNotExist, PasswordResetCode.DoesNotExist):
            raise ValidationError({"detail": "Invalid or expired reset request."})

        if rec.is_expired():
            raise ValidationError({"detail": "This reset request has expired. Start again."})

        user.set_password(new_password)
        user.save()
        rec.used = True
        rec.save(update_fields=["used"])

        # This flow is the account-recovery path — there is no "current
        # session" to spare, and if the reset was triggered because a device
        # was stolen/compromised, every existing session must die right now.
        from .revocation import revoke_sessions
        revoke_sessions(user, list(user.sessions.filter(revoked_at__isnull=True)))

        return Response({"detail": "Password changed successfully. Please log in."})


# =====================================================
# ADMIN VIEWS
# =====================================================

class AdminStatsView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request):
        from .models import TeacherProfile

        total_users = User.objects.count()
        active_enrollments = Enrollment.objects.filter(status=Enrollment.STATUS_ACTIVE).count()

        # Courses / forum / payments live in apps that may be absent or empty in
        # some deployments. Never let a missing app 500 the dashboard.
        active_courses = 0
        try:
            from courses.models import Course
            active_courses = (
                Course.objects.filter(is_active=True).count()
                if hasattr(Course, "is_active") else Course.objects.count()
            )
        except Exception:
            active_courses = 0

        forum_posts = 0
        try:
            from forum.models import ForumPost
            forum_posts = ForumPost.objects.count()
        except Exception:
            forum_posts = 0

        # Revenue only means something once a paying gateway is wired. While the
        # provider is "free"/manual there are no paid orders, so this is 0.
        total_revenue = 0
        try:
            from payments.models import Order
            total_revenue = (
                Order.objects
                .filter(status=Order.STATUS_PAID)
                .aggregate(total=models.Sum("amount"))["total"]
            ) or 0
        except Exception:
            total_revenue = 0

        # Pending approvals = academy (Faculty) applications awaiting review.
        # (Skill/Guest auto-lists, so it never pends.) This counts the track
        # status directly, which also catches guests who later applied for
        # academy — they have an active role but a pending academy track.
        pending_approvals = TeacherProfile.objects.filter(
            academy_status=TeacherProfile.TRACK_PENDING
        ).count()

        # Surface the active payment mode so the admin UI can adapt.
        payment_provider = getattr(settings, "PAYMENT_PROVIDER", "free")

        return Response({
            "total_users": total_users,
            "active_courses": active_courses,
            "active_enrollments": active_enrollments,
            "forum_posts": forum_posts,
            "total_revenue": total_revenue,
            "pending_approvals": pending_approvals,
            "payment_provider": payment_provider,
        })


class AdminUserListView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request):
        qs = (
            User.objects
            .select_related()
            .prefetch_related("user_roles__role")
            .order_by("-date_joined")
        )

        search = request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(
                models.Q(email__icontains=search)
                | models.Q(username__icontains=search)
                | models.Q(learner_profiles__full_name__icontains=search)
                | models.Q(learner_profiles__display_name__icontains=search)
            ).distinct()

        role = request.query_params.get("role", "").strip().upper()
        if role:
            qs = qs.filter(
                user_roles__role__name=role,
                user_roles__is_active=True,
            ).distinct()

        def _bool(val):
            if val in (None, ""):
                return None
            return str(val).lower() in ("true", "1", "yes")

        is_verified = _bool(request.query_params.get("is_verified"))
        if is_verified is not None:
            qs = qs.filter(is_verified=is_verified)

        is_active = _bool(request.query_params.get("is_active"))
        if is_active is not None:
            qs = qs.filter(is_active=is_active)

        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = min(100, max(1, int(request.query_params.get("page_size", 25))))
        except (TypeError, ValueError):
            page_size = 25

        count = qs.count()
        start = (page - 1) * page_size
        results = qs[start:start + page_size]

        return Response({
            "count": count,
            "results": AdminUserListSerializer(results, many=True).data,
        })


class AdminUserDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request, user_id):
        user = (
            User.objects
            .select_related()
            .prefetch_related(
                "user_roles__role",
                Prefetch("enrollments", queryset=Enrollment.objects.select_related("course")),
            )
            .filter(id=user_id)
            .first()
        )
        if not user:
            return Response({"detail": "User not found."}, status=404)
        return Response(AdminUserDetailSerializer(user).data)

    def patch(self, request, user_id):
        user = User.objects.filter(id=user_id).first()
        if not user:
            return Response({"detail": "User not found."}, status=404)

        # is_moderator isn't a User field — it's a UserRole side-effect, so it
        # can't go through AdminUserUpdateSerializer's ModelSerializer.save().
        data = request.data
        is_moderator = None
        if "is_moderator" in data:
            data = {k: v for k, v in data.items() if k != "is_moderator"}
            is_moderator = bool(request.data.get("is_moderator"))

        serializer = AdminUserUpdateSerializer(user, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        if is_moderator is not None:
            role, _ = Role.objects.get_or_create(name=Role.MODERATOR)
            UserRole.objects.update_or_create(
                user=user, role=role, defaults={"is_active": is_moderator}
            )

        user = (
            User.objects
            .select_related()
            .prefetch_related(
                "user_roles__role",
                Prefetch("enrollments", queryset=Enrollment.objects.select_related("course")),
            )
            .get(id=user.id)
        )
        return Response(AdminUserDetailSerializer(user).data)


class AdminTeacherApprovalListView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request):
        from .models import TeacherProfile
        from .serializers import TeacherTrackApprovalSerializer

        qs = (
            TeacherProfile.objects
            .filter(academy_status=TeacherProfile.TRACK_PENDING)
            .select_related("user")
            .order_by("-created_at")
        )
        return Response(TeacherTrackApprovalSerializer(qs, many=True, context={"request": request}).data)


class AdminTeacherApprovalActionView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def post(self, request, approval_id):
        from .models import TeacherProfile, Role

        action = request.data.get("action", "").lower()
        if action not in ("approve", "reject"):
            raise ValidationError({"action": "Must be 'approve' or 'reject'."})

        # `approval_id` is the TeacherProfile primary key (see the list view).
        tp = (
            TeacherProfile.objects
            .select_related("user")
            .filter(pk=approval_id, academy_status=TeacherProfile.TRACK_PENDING)
            .first()
        )
        if not tp:
            return Response({"detail": "Approval request not found."}, status=404)

        if action == "approve":
            tp.academy_status = TeacherProfile.TRACK_APPROVED
            tp.sync_type_from_tracks()
            tp.save(update_fields=["academy_status", "teacher_type", "is_approved"])

            # Make sure the TEACHER role is active + stamped so they can enter
            # the academy dashboard. (A guest who added academy already had an
            # active role; this is a no-op for them.)
            teacher_role, _ = Role.objects.get_or_create(name=Role.TEACHER)
            ur, _ = UserRole.objects.get_or_create(
                user=tp.user, role=teacher_role,
                defaults={"is_active": True, "approved_at": timezone.now(),
                          "approved_by": request.user},
            )
            if not ur.is_active or ur.approved_at is None:
                ur.is_active = True
                ur.approved_at = ur.approved_at or timezone.now()
                ur.approved_by = ur.approved_by or request.user
                ur.save(update_fields=["is_active", "approved_at", "approved_by"])

            return Response({"detail": "Teacher approved for Academy.", "id": str(tp.pk)})
        else:
            # Reject the academy application; the skill track (if any) is untouched.
            tp.academy_status = TeacherProfile.TRACK_REJECTED
            tp.academy_rejection_reason = (request.data.get("reason") or "").strip()
            tp.academy_rejected_at = timezone.now()
            tp.sync_type_from_tracks()
            tp.save(update_fields=["academy_status", "academy_rejection_reason",
                                   "academy_rejected_at", "teacher_type", "is_approved"])

            # If no track survives, deactivate the teacher role so they fall back
            # to being a plain learner.
            if not tp.approved_tracks():
                UserRole.objects.filter(
                    user=tp.user, role__name="TEACHER"
                ).update(is_active=False, approved_at=None)

            return Response({"detail": "Academy application rejected.", "id": str(tp.pk)})
