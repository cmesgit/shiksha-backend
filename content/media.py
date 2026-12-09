"""Media library: which picture is used where.

design_handoff_content_studio Phase 4.

Note: There is no ``MediaAsset``. The handoff spec proposed one, but
``ContentImage`` already had six of its seven fields, auto-populates its own
dimensions, and is already routed at ``admin/editor-images``. Building a second
image table would have left the CMS with two libraries and two upload
endpoints. Only ``original_name`` was missing, plus ``MediaUsage`` to record
the reverse direction.

Note: The owning field on a post is ``BlogPost.cover``, NOT ``cover_image`` as the
spec says. Getting that wrong makes the backfill silently find nothing.
"""
import json
import re
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from .models import ContentImage, MediaUsage

# Every (model, field) that can point at a picture. Adding an image field
# anywhere means adding it here, or the Pictures screen will under-report and
# a delete that breaks a live page will be allowed through.
OWNED_IMAGE_FIELDS = [
    ("content", "BlogPost", "cover"),
    ("content", "ShowcaseCourse", "image"),
    ("content", "HomeContentBlock", "image"),
    ("content", "HomeListItem", "image"),
    ("content", "Announcement", "image"),
    # Cross-app on purpose. `Course.thumbnail` is the picture BOTH public
    # surfaces read — /courses reads it directly and the homepage's featured
    # grid prefers it ahead of the showcase card's own image — so it is the
    # single most important image on the site, and until now the library
    # had never heard of it: no usage count, and the 409 delete guard could
    # not protect it. `Board.logo` is the featured grid's second fallback and
    # has the same problem.
    ("courses", "Course", "thumbnail"),
    ("courses", "Board", "logo"),
]

# Fields whose *content* embeds pictures by URL rather than owning one in a
# FileField. A picture referenced only here used to report "used on 0 pages"
# and delete cleanly, leaving a broken image on a live post — which is both the
# exact breakage the 409 guard exists to prevent and, per ContentImage's own
# docstring, the main thing the library is for.
EMBEDDING_FIELDS = [
    ("content", "BlogPost", "body_html"),
    ("content", "BlogPost", "body_blocks"),
]

# Matches both HTML attributes (src="…") and JSON keys ("src": "…") — the
# block editor stores its bodies as JSON, where the key carries a closing quote
# before the colon.
_SRC_RE = re.compile(r'(?:src|href|url)["\']?\s*[=:]\s*["\']([^"\']+)["\']', re.I)


def _storage_name(url):
    """Turn a URL as written in a body into a stored file path.

    Handles absolute CDN URLs, site-relative /media/ paths and bare paths.
    """
    path = urlsplit(url or "").path
    media = getattr(settings, "MEDIA_URL", "") or "/media/"
    if media and media in path:
        path = path.split(media, 1)[1]
    return unquote(path).lstrip("/")


def assets_referenced_in(value, apps=None):
    """Every library row a body field points at.

    Matches on the exact stored path first, then falls back to the basename —
    Bunny rewrites the prefix, so an absolute CDN URL shares only the filename
    with what ``ContentImage.file`` holds. The fallback can over-match if two
    uploads share a basename, and that is the right direction to err: a
    spurious usage blocks a delete, a missed one breaks a published page.
    """
    if not value:
        return []
    text = value if isinstance(value, str) else json.dumps(value)
    names = {n for n in (_storage_name(u) for u in _SRC_RE.findall(text)) if n}
    if not names:
        return []

    model = apps.get_model("content", "ContentImage") if apps else ContentImage
    query = Q()
    for name in names:
        query |= Q(file=name) | Q(file__endswith="/" + name.rsplit("/", 1)[-1])
    return list(model.objects.filter(query).distinct())


def _iter_owners(apps=None):
    """Yield (model, field_name) for every owning image field."""
    getter = apps.get_model if apps else _default_get_model
    for app_label, model_name, field in OWNED_IMAGE_FIELDS:
        try:
            yield getter(app_label, model_name), field
        except LookupError:
            continue


def _default_get_model(app_label, model_name):
    from django.apps import apps as global_apps
    return global_apps.get_model(app_label, model_name)


def asset_for_file(name, apps=None, defaults=None):
    """Find (or create) the library row for a stored file path."""
    model = apps.get_model("content", "ContentImage") if apps else ContentImage
    asset = model.objects.filter(file=name).first()
    if asset is not None:
        return asset, False
    payload = {"file": name}
    payload.update(defaults or {})
    if "original_name" not in payload:
        payload["original_name"] = name.rsplit("/", 1)[-1]
    return model.objects.create(**payload), True


def sync_usages_for(obj, field_names=None):
    """Make ``MediaUsage`` agree with what ``obj``'s image fields point at now.

    Called after an owner is saved. Removes stale rows as well as adding new
    ones — without the removal half, swapping an image out of a post would
    leave the old one reporting a usage that no longer exists, and it could
    never be deleted.
    """
    cls_name = obj.__class__.__name__
    fields = field_names or [
        f for (_, model_name, f) in OWNED_IMAGE_FIELDS if model_name == cls_name
    ]
    embedding = [
        f for (_, model_name, f) in EMBEDDING_FIELDS
        if model_name == cls_name and (field_names is None or f in field_names)
    ]
    if not fields and not embedding:
        return

    ct = ContentType.objects.get_for_model(obj.__class__)
    for field in embedding:
        _sync_embedded(obj, field, ct)

    for field in fields:
        stored = getattr(obj, field, None)
        name = getattr(stored, "name", None) or ""
        # str() because object_id is a CharField spanning integer-PK content
        # models and UUID-PK courses models — see MediaUsage's docstring.
        pk = str(obj.pk)
        existing = MediaUsage.objects.filter(
            content_type=ct, object_id=pk, field_name=field,
        )
        if not name:
            existing.delete()
            continue
        asset, _ = asset_for_file(name)
        existing.exclude(asset=asset).delete()
        MediaUsage.objects.get_or_create(
            asset=asset, content_type=ct, object_id=pk, field_name=field,
        )


def _sync_embedded(obj, field, ct):
    """Usages for one body field, which can reference many pictures at once.

    ``field_name`` is part of MediaUsage's unique key alongside the asset, so
    several assets sharing one field is a normal shape, not a collision.
    """
    referenced = assets_referenced_in(getattr(obj, field, None))
    keep = {a.pk for a in referenced}
    rows = MediaUsage.objects.filter(
        content_type=ct, object_id=str(obj.pk), field_name=field,
    )
    # Removing the stale half matters as much as adding: deleting an image from
    # a post must release it, or it can never be deleted from the library.
    rows.exclude(asset_id__in=keep).delete()
    for asset in referenced:
        MediaUsage.objects.get_or_create(
            asset=asset, content_type=ct, object_id=str(obj.pk), field_name=field,
        )


# Where to go to remove the picture, per model. The refusal dialog used to
# offer one hardcoded destination (the homepage tab) for every usage, so a
# picture used as a blog cover sent the editor to a screen the post isn't on.
_USAGE_URLS = {
    "blogpost": lambda usage: f"/content/blogs/{usage.object_id}",
    "showcasecourse": lambda usage: "/content/cards",
    "homecontentblock": lambda usage: "/content/pages/home",
    "homelistitem": lambda usage: "/content/pages/home",
    # The ticker queue lives on the notices screen until Phase 2 gives it a
    # screen of its own; point there rather than leave the "Open" button dead.
    "announcement": lambda usage: "/content/questions",
    # Courses and boards are both edited on the same Admin screen; it has no
    # per-row route, so the destination is the list itself. An empty string
    # here would render an "Open" button that goes nowhere.
    "course": lambda usage: "/courses",
    "board": lambda usage: "/courses",
}


def usage_payload(asset):
    """``used_in[]`` — what a delete would break, in words a person can act on."""
    out = []
    # `.all()`, not `.select_related(...)` — the latter builds a new queryset
    # that ignores the caller's prefetch cache, costing a query per usage.
    for usage in asset.usages.all():
        target = usage.target
        label = usage.content_type.name
        title = ""
        if target is not None:
            # "name" is last and exists for courses.Board, whose label field
            # is `name`. Without it a board usage reads "Board #<uuid>", which
            # tells an editor nothing about which board they would break.
            for candidate in ("title", "heading", "question", "message", "label", "name"):
                value = getattr(target, candidate, "")
                if value:
                    title = str(value)
                    break
        out.append({
            "kind": usage.content_type.model,
            "kind_label": label,
            "title": title or f"{label} #{usage.object_id}",
            "field": usage.field_name,
            "object_id": usage.object_id,
            "url": _USAGE_URLS.get(usage.content_type.model, lambda u: "")(usage),
        })
    return out
