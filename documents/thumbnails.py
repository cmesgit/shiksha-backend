"""Card thumbnails for Explore documents.

A thumbnail is a small JPEG of a document's first page (or of the picture
itself, for an image upload). Explore cards show it in place of the coloured
cover; a document without one keeps the coloured cover, so a failure here only
ever costs a picture.

It is derived from `Document.file`, which always holds the set's FIRST file,
and it has to stay correct on every write path (upload, new version, Research
Hub publishing, the Django admin). So a post_save signal decides whether the
file has changed since the last render and, after the transaction commits,
hands the work to Celery — reading a 50 MB PDF back out of Bunny must not sit
inside the upload request.

`thumbnail_source` records which `file.name` the thumbnail was rendered from.
It is written even when nothing could be rendered (a DOCX, an encrypted PDF),
so those are tried once per file rather than on every save of the row.
"""
import io
import logging
import tempfile
import uuid

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Document

logger = logging.getLogger(__name__)

# Rendered width in pixels. Cards are ~300–380 CSS px wide; this covers a 1.5×
# screen without shipping a full-size page image to every card in the grid.
THUMB_WIDTH = 560
JPEG_QUALITY = 78
# Tallest picture kept (a portrait A4 page at THUMB_WIDTH is ~790px).
MAX_THUMB_HEIGHT = 2000
IMAGE_TYPES = {"PNG", "JPG", "JPEG", "WEBP", "GIF", "BMP"}
RENDERABLE_TYPES = IMAGE_TYPES | {"PDF"}
MAX_SET_FILES_TRIED = 5


def _filetype(doc):
    ft = (doc.filetype or "").strip().upper()
    if ft:
        return ft
    name = (doc.file.name or "") if doc.file else ""
    return name.rsplit(".", 1)[-1].upper() if "." in name else ""


def _to_jpeg(image):
    from PIL import Image

    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        bg = Image.new("RGB", image.size, (255, 255, 255))
        bg.paste(image, mask=image.split()[-1])
        image = bg
    elif image.mode != "RGB":
        image = image.convert("RGB")
    if image.width > THUMB_WIDTH:
        height = max(1, round(image.height * THUMB_WIDTH / image.width))
        image = image.resize((THUMB_WIDTH, height), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
    return out.getvalue()


def render_thumbnail(source, filetype):
    """JPEG bytes for the first page / the picture, or None if not renderable.

    `source` is a filesystem path or the raw bytes. Pass a path for real
    uploads: PDFium then reads the pages it needs from disk instead of holding
    a 50 MB PDF in the worker's memory.
    """
    filetype = (filetype or "").upper()
    if filetype == "PDF":
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(source)
        try:
            if len(pdf) == 0:
                return None
            page = pdf[0]
            try:
                width_pt, height_pt = page.get_size()
                scale = THUMB_WIDTH / max(width_pt, 1)
                # A page can declare any size. Without this cap a 1pt-wide,
                # 14400pt-tall page asks PDFium for a bitmap millions of pixels
                # tall — a memory bomb in the worker, not a thumbnail.
                scale = min(scale, MAX_THUMB_HEIGHT / max(height_pt, 1))
                bitmap = page.render(scale=scale)
                try:
                    return _to_jpeg(bitmap.to_pil())
                finally:
                    bitmap.close()
            finally:
                page.close()
        finally:
            pdf.close()
    if filetype in IMAGE_TYPES:
        from PIL import Image

        opened = Image.open(source if isinstance(source, str) else io.BytesIO(source))
        with opened as image:
            image.seek(0)  # first frame of a GIF
            image.draft("RGB", (THUMB_WIDTH, MAX_THUMB_HEIGHT))  # JPEG: decode at reduced size
            image.thumbnail((THUMB_WIDTH, MAX_THUMB_HEIGHT))
            return _to_jpeg(image.copy())
    return None


def _ext_type(name):
    return name.rsplit(".", 1)[-1].upper() if "." in (name or "") else ""


def _candidates(doc):
    """(FieldFile, filetype) to try, in order: the set's first file, then the
    rest of the set. A set that opens with a DOCX and carries a PDF second
    should still get a picture."""
    out = [(doc.file, _filetype(doc))] if doc.file else []
    seen = {doc.file.name} if doc.file else set()
    for f in doc.files.filter(is_removed=False).order_by("order", "id")[:MAX_SET_FILES_TRIED]:
        if f.file and f.file.name not in seen:
            seen.add(f.file.name)
            out.append((f.file, (f.filetype or "").upper() or _ext_type(f.file.name)))
    return out


def _render_fieldfile(fieldfile, filetype):
    """Copy the stored file to a temp file in chunks, then render from disk."""
    if (filetype or "").upper() not in RENDERABLE_TYPES:
        return None
    with tempfile.NamedTemporaryFile(suffix="." + filetype.lower()) as tmp:
        with fieldfile.open("rb") as fh:
            for chunk in fh.chunks():
                tmp.write(chunk)
        tmp.flush()
        return render_thumbnail(tmp.name, filetype)


def needs_thumbnail(doc):
    return (doc.file.name if doc.file else "") != (doc.thumbnail_source or "")


def generate_thumbnail(doc_id, force=False):
    """Render and store the thumbnail for one document. Never raises.

    `force` re-renders even when the current file was already tried — for
    retrying documents that got no picture under an older renderer."""
    doc = Document.objects.filter(pk=doc_id).first()
    if doc is None or not (force or needs_thumbnail(doc)):
        return "skipped"

    source = doc.file.name if doc.file else ""
    old = doc.thumbnail.name if doc.thumbnail else ""
    jpeg = None
    for fieldfile, filetype in _candidates(doc):
        try:
            jpeg = _render_fieldfile(fieldfile, filetype)
        except Exception:
            logger.exception("Explore thumbnail: could not render document %s (%s)", doc_id, fieldfile.name)
            jpeg = None
        if jpeg:
            break

    new_name = ""
    if jpeg:
        field = Document._meta.get_field("thumbnail")
        stored = field.generate_filename(doc, f"{doc.pk}-{uuid.uuid4().hex[:8]}.jpg")
        new_name = field.storage.save(stored, ContentFile(jpeg))

    # `.update()`, not `.save()`: no signal re-entry, no `updated_at` bump.
    # The source guard makes a concurrent file replacement win — this render
    # is then stale and its result is dropped rather than written over it.
    same_file = Q(file=source) if source else (Q(file="") | Q(file__isnull=True))
    written = Document.objects.filter(same_file, pk=doc_id).update(
        thumbnail=new_name, thumbnail_source=source,
    )
    if not written:
        if new_name:
            _delete_quietly(new_name)
        return "stale"
    if old and old != new_name:
        _delete_quietly(old)
    return "rendered" if new_name else "none"


def _delete_quietly(name):
    try:
        Document._meta.get_field("thumbnail").storage.delete(name)
    except Exception:
        logger.warning("Explore thumbnail: could not delete old file %s", name, exc_info=True)


def _enqueue(doc_id):
    from .tasks import render_document_thumbnail

    try:
        render_document_thumbnail.delay(doc_id)
    except Exception:
        # A broker outage must not fail the upload; the backfill command
        # (`explore_thumbnails`) picks up anything missed.
        logger.warning("Explore thumbnail: could not queue document %s", doc_id, exc_info=True)


@receiver(post_save, sender=Document, dispatch_uid="documents_queue_thumbnail")
def queue_thumbnail(sender, instance, raw=False, **kwargs):
    if raw:
        return
    fields = kwargs.get("update_fields")
    if fields is not None and "file" not in fields:
        return
    if not needs_thumbnail(instance):
        return
    transaction.on_commit(lambda pk=instance.pk: _enqueue(pk), robust=True)
