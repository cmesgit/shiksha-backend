"""Explore card thumbnails (documents/thumbnails.py)."""
import io
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from .models import Document, DocumentFile
from .thumbnails import MAX_THUMB_HEIGHT, THUMB_WIDTH, generate_thumbnail, render_thumbnail


def _png(color=(200, 30, 30), size=(800, 1000)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


def _pdf(color=(200, 30, 30)):
    """A real one-page PDF (Pillow writes the image as the page)."""
    out = io.BytesIO()
    Image.new("RGB", (595, 842), color).save(out, format="PDF")
    return out.getvalue()


def _pixel(jpeg):
    with Image.open(io.BytesIO(jpeg)) as im:
        return im.size, im.convert("RGB").getpixel((im.width // 2, im.height // 2))


class RenderTest(TestCase):
    def test_pdf_first_page_is_rendered_at_card_width(self):
        size, px = _pixel(render_thumbnail(_pdf(), "PDF"))
        self.assertEqual(size[0], THUMB_WIDTH)
        self.assertGreater(size[1], size[0])  # portrait page stays portrait
        self.assertGreater(px[0], 150)
        self.assertLess(px[1], 90)

    def test_image_upload_is_its_own_thumbnail(self):
        size, px = _pixel(render_thumbnail(_png(color=(20, 40, 200)), "png"))
        self.assertEqual(size[0], THUMB_WIDTH)
        self.assertGreater(px[2], 150)

    def test_transparent_png_gets_a_white_background_not_black(self):
        out = io.BytesIO()
        Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(out, format="PNG")
        _size, px = _pixel(render_thumbnail(out.getvalue(), "PNG"))
        self.assertGreater(min(px), 240)

    def test_a_freak_page_size_cannot_ask_for_a_giant_bitmap(self):
        """1pt wide x 14400pt tall: scaling to card width alone would ask PDFium
        for a 560 x 8,064,000 bitmap."""
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument.new()
        pdf.new_page(1, 14400)
        out = io.BytesIO()
        pdf.save(out)
        size, _px = _pixel(render_thumbnail(out.getvalue(), "PDF"))
        self.assertLessEqual(size[1], MAX_THUMB_HEIGHT)

    def test_renders_from_a_path_as_well_as_bytes(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
            tmp.write(_pdf())
            tmp.flush()
            size, _px = _pixel(render_thumbnail(tmp.name, "PDF"))
        self.assertEqual(size[0], THUMB_WIDTH)

    def test_unrenderable_types_give_none(self):
        self.assertIsNone(render_thumbnail(b"PK\x03\x04 not really", "DOCX"))


class ThumbnailLifecycleTest(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = tempfile.mkdtemp(prefix="shiksha-thumb-tests-")
        cls.override = override_settings(MEDIA_ROOT=cls.media, CELERY_TASK_ALWAYS_EAGER=True)
        cls.override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.override.disable()
        shutil.rmtree(cls.media, ignore_errors=True)

    def setUp(self):
        self.owner = get_user_model().objects.create_user(
            username="thumb-owner", email="thumb-owner@example.com", password="pw12345!")
        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)

    def _upload(self, name, body, content_type):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post("/api/explore/documents/", {
                "title": f"Thumb {name}",
                "file": SimpleUploadedFile(name, body, content_type=content_type),
            })
        self.assertEqual(res.status_code, 201, res.content)
        return Document.objects.get(pk=res.json()["id"])

    def test_uploading_a_pdf_renders_a_thumbnail_and_the_card_carries_it(self):
        doc = self._upload("notes.pdf", _pdf(), "application/pdf")
        self.assertTrue(doc.thumbnail.name.endswith(".jpg"), doc.thumbnail.name)
        self.assertEqual(doc.thumbnail_source, doc.file.name)
        card = self.client.get(f"/api/explore/documents/{doc.pk}/").json()["doc"]
        self.assertTrue(card["thumbnail_url"].endswith(doc.thumbnail.name.rsplit("/", 1)[-1]))
        listed = self.client.get("/api/explore/documents/").json()["results"]
        self.assertTrue(listed[0]["thumbnail_url"])

    def test_a_docx_is_tried_once_and_the_card_keeps_its_cover(self):
        doc = self._upload("essay.docx", b"PK\x03\x04 fake docx",
                           "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertEqual(doc.thumbnail.name, "")
        self.assertEqual(doc.thumbnail_source, doc.file.name)  # recorded as tried
        self.assertEqual(generate_thumbnail(doc.pk), "skipped")
        card = self.client.get(f"/api/explore/documents/{doc.pk}/").json()["doc"]
        self.assertEqual(card["thumbnail_url"], "")

    def test_a_broken_pdf_does_not_fail_the_upload(self):
        doc = self._upload("broken.pdf", b"%PDF-1.4 not a pdf", "application/pdf")
        self.assertEqual(doc.thumbnail.name, "")

    def test_replacing_the_file_re_renders_and_drops_the_old_picture(self):
        doc = self._upload("first.pdf", _pdf(), "application/pdf")
        first = doc.thumbnail.name
        storage = doc.thumbnail.storage
        with self.captureOnCommitCallbacks(execute=True):
            doc.file.save("second.pdf", ContentFile(_pdf(color=(10, 160, 10))), save=False)
            doc.save()
        doc.refresh_from_db()
        self.assertNotEqual(doc.thumbnail.name, first)
        self.assertFalse(storage.exists(first))
        _size, px = _pixel(doc.thumbnail.read())
        self.assertGreater(px[1], 120)

    def test_deleting_the_document_deletes_its_thumbnail_too(self):
        """Explore media is a public zone: "deleted" must mean the first page
        stops being retrievable as well, not just the file."""
        doc = self._upload("gone.pdf", _pdf(), "application/pdf")
        thumb, storage = doc.thumbnail.name, doc.thumbnail.storage
        self.assertTrue(storage.exists(thumb))
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.delete(f"/api/explore/documents/{doc.pk}/")
        self.assertEqual(res.status_code, 200, res.content)
        doc.refresh_from_db()
        self.assertEqual(doc.thumbnail.name, "")
        self.assertFalse(storage.exists(thumb))

    def test_a_set_that_opens_with_a_docx_uses_its_pdf(self):
        doc = self._upload("first.docx", b"PK\x03\x04 fake docx",
                           "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertEqual(doc.thumbnail.name, "")
        DocumentFile.objects.create(
            document=doc, owner=self.owner, order=1, filetype="PDF",
            file=ContentFile(_pdf(color=(10, 160, 10)), name="second.pdf"))
        out = io.StringIO()
        call_command("explore_thumbnails", stdout=out)
        self.assertIn("0 document(s)", out.getvalue())  # tried already: plain run skips it
        call_command("explore_thumbnails", "--retry-empty", stdout=io.StringIO())
        doc.refresh_from_db()
        self.assertTrue(doc.thumbnail.name)
        _size, px = _pixel(doc.thumbnail.read())
        self.assertGreater(px[1], 120)  # the green PDF, not nothing

    def test_a_counter_save_does_not_queue_a_render(self):
        doc = self._upload("count.pdf", _pdf(), "application/pdf")
        with self.captureOnCommitCallbacks() as callbacks:
            doc.view_count += 1
            doc.save(update_fields=["view_count"])
        self.assertEqual(callbacks, [])

    def test_backfill_command_renders_rows_that_predate_the_hook(self):
        doc = self._upload("old.pdf", _pdf(), "application/pdf")
        Document.objects.filter(pk=doc.pk).update(thumbnail="", thumbnail_source="")
        out = io.StringIO()
        call_command("explore_thumbnails", "--dry-run", stdout=out)
        self.assertIn("1 document(s) need a thumbnail", out.getvalue())
        self.assertEqual(Document.objects.get(pk=doc.pk).thumbnail.name, "")
        call_command("explore_thumbnails", stdout=io.StringIO())
        self.assertTrue(Document.objects.get(pk=doc.pk).thumbnail.name)
        out = io.StringIO()
        call_command("explore_thumbnails", stdout=out)
        self.assertIn("0 document(s)", out.getvalue())
