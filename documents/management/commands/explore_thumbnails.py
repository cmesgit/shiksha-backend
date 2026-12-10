"""Render Explore card thumbnails for documents that do not have one yet.

New uploads get theirs from the post_save hook in documents/thumbnails.py.
This covers the rows that existed before that hook, and anything a Celery or
broker outage missed. It renders in-process (no worker needed) and reads every
pending file from storage — an HTTP GET per document on Bunny — which is why it
is a command and not a data migration.

    explore_thumbnails --dry-run    # list what is pending, write nothing
    explore_thumbnails              # render them
    explore_thumbnails --retry-empty   # also retry documents that got no picture

Idempotent: a document whose thumbnail was rendered from its current file is
skipped, so re-running after a partial failure picks up where it stopped. A
file that cannot be rendered (DOCX, encrypted PDF) is recorded as tried and is
not retried until the file changes.
"""
from django.core.management.base import BaseCommand
from django.db.models import F, Q

from documents.models import Document
from documents.thumbnails import generate_thumbnail


class Command(BaseCommand):
    help = "Render first-page thumbnails for Explore documents that lack one."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report only; write nothing.")
        parser.add_argument(
            "--retry-empty", action="store_true",
            help="Also retry documents that were tried and got no picture "
                 "(after the renderer learns a new file type or set rule).",
        )

    def handle(self, *args, **options):
        with_file = Document.objects.exclude(file="").exclude(file__isnull=True)
        wanted = ~Q(thumbnail_source=F("file"))
        if options["retry_empty"]:
            wanted |= Q(thumbnail="", is_removed=False)
        pending = with_file.filter(wanted).order_by("pk")
        total = pending.count()
        self.stdout.write(f"{total} document(s) need a thumbnail.")
        if options["dry_run"]:
            for doc in pending.only("pk", "title", "filetype"):
                self.stdout.write(f"  {doc.pk}  {doc.filetype or '?':5}  {doc.title}")
            return
        counts = {}
        for pk in pending.values_list("pk", flat=True):
            outcome = generate_thumbnail(pk, force=options["retry_empty"])
            counts[outcome] = counts.get(outcome, 0) + 1
            self.stdout.write(f"  {pk}: {outcome}")
        summary = ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing to do"
        self.stdout.write(self.style.SUCCESS(f"Done: {summary}."))
