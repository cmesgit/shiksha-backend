"""skills/listing_intro_video.py — per-LISTING Bunny intro clip.

The point of multi-skill is that a guitar clip does not advertise a welding
class, so the intro video moves from "one per expert" to "one per listing".

Mirrors views_intro_video.py's expert-level flow — same steps, same status
codes — but scoped to a listing the caller owns:

    POST /skill/teacher/listings/<id>/intro-video/            → {video_id, library_id, expire, signature}
    POST /skill/teacher/listings/<id>/intro-video/save/       ← {video_id}
    GET  /skill/teacher/listings/<id>/intro-video/status/     → {intro_video_status, ...}

The single POST returns the upload ticket in one round trip (the expert flow
splits create + sign across two calls; there is no reason for a second hop).
The browser then resumable-uploads the file straight to Bunny's TUS endpoint
using that per-video signature (never the master AccessKey) — see
config/bunny_signing.py and the frontend's useBunnyUpload hook.

The Bunny calls and the duration limit live in skills/intro_video.py.
"""
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .listing_views import expert_or_403
from .models import PendingIntroVideoUpload
from .intro_video import (
    BunnyUnavailable,
    attach,
    create_bunny_video,
    needs_sync,
    restore,
    snapshot,
    sync_intro_video,
)
from config.bunny_signing import bunny_tus_ticket


def _listing_or_404(request, listing_id):
    from rest_framework.exceptions import NotFound
    expert = expert_or_403(request)
    listing = expert.listings.filter(id=listing_id).first()
    if not listing:
        raise NotFound("Skill not found.")
    return listing


def _video_state(listing):
    return {
        "intro_video_status": listing.intro_video_status,
        "intro_video_thumbnail_url": listing.intro_video_thumbnail_url,
        "intro_video_duration": listing.intro_video_duration,
        "intro_video_embed_url": listing.intro_video_embed_url(),
    }


class ListingIntroVideoView(APIView):
    """POST — create the Bunny video and hand back a direct-upload ticket."""
    permission_classes = [IsAuthenticated]

    def post(self, request, listing_id):
        listing = _listing_or_404(request, listing_id)
        title = request.data.get("title") or f"{listing.title} — intro"
        try:
            video_id = create_bunny_video(title)
        except BunnyUnavailable as e:
            return Response({"error": str(e)}, status=502)
        # Unlike the other two flows this view mints the guid and signs the
        # ticket in ONE call, so there was no record anywhere of who asked for
        # it — which left ListingIntroVideoSaveView with nothing to check a
        # client-supplied video_id against. Persist the claim here so the save
        # step can refuse a guid this caller never created.
        #
        # Reuses PendingIntroVideoUpload rather than adding a third near
        # identical bookkeeping table: same app, same lifecycle, and video_id
        # is unique across it, so an expert-profile slot and a listing slot
        # can never collide.
        PendingIntroVideoUpload.objects.create(
            video_id=video_id, created_by=request.user,
        )
        return Response(bunny_tus_ticket(video_id))


class ListingIntroVideoSaveView(APIView):
    """POST — record the uploaded video against the listing.

    Asks Bunny for the real status instead of assuming "Uploaded", and
    refuses a clip longer than the limit.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, listing_id):
        listing = _listing_or_404(request, listing_id)
        video_id = request.data.get("video_id")
        if not video_id:
            return Response({"error": "video_id is required."}, status=400)

        # _listing_or_404 proves the LISTING is the caller's; it says nothing
        # about the guid. Without this, attach() bound any client-supplied
        # Bunny guid to your own listing — republishing another expert's clip
        # under your name, and (because sync_intro_video fetches metadata for
        # whatever guid it is given) leaking the exact duration of an
        # arbitrary video through the too-long rejection message.
        owns_pending = PendingIntroVideoUpload.objects.filter(
            video_id=video_id, created_by=request.user
        ).exists()
        owns_current = listing.intro_video_bunny_id == video_id
        if not (owns_pending or owns_current):
            return Response(
                {"error": "Unknown video_id. Start the upload with "
                          "intro-video/ first."},
                status=403,
            )

        previous = snapshot(listing)
        attach(listing, video_id)

        _, error = sync_intro_video(listing)
        if error:
            # A rejected replacement is a no-op — put the previous clip back.
            restore(listing, previous)
            return Response({"error": error}, status=400)

        if listing.intro_video_status is None:
            listing.intro_video_status = 1  # Uploaded; still transcoding.
            listing.save(update_fields=["intro_video_status", "updated_at"])

        # Consume the claim, matching the other two save views. Left in place
        # on the error path above so a rejected clip can be re-saved without
        # minting a fresh slot.
        PendingIntroVideoUpload.objects.filter(
            video_id=video_id, created_by=request.user
        ).delete()
        return Response(_video_state(listing))


class ListingIntroVideoStatusView(APIView):
    """GET — poll Bunny while it transcodes; 4 = Finished, 5 = Error."""
    permission_classes = [IsAuthenticated]

    def get(self, request, listing_id):
        listing = _listing_or_404(request, listing_id)
        if needs_sync(listing):
            sync_intro_video(listing)
        return Response(_video_state(listing))
