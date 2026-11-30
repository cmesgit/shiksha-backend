"""Give the "Get the app" homepage band a HomeSectionOrder row.

Same reasoning as 0039_ticker_band_section_order.py: adding a value to
`HomeSection` does not create the ordering row that makes it real — the
public endpoint only ever returns rows that exist, and the admin `reorder`
action validates its payload against the existing row set, so a section
with no row here is invisible everywhere until one exists.

Appended last, not slotted in, for the same reason: its position on an
already-arranged homepage is an admin's decision (they can drag it
anywhere via the Content Studio page editor), and inserting it mid-list
would silently renumber every section below it.

`is_visible=True` is safe: the section renders real, static copy (and the
QR card/APK link) the moment it exists, with nothing to break — unlike
ticker_band, there is no "renders nothing until configured" gap here.
"""
from django.db import migrations

SECTION = "download_app"


def add_row(apps, schema_editor):
    HomeSectionOrder = apps.get_model("content", "HomeSectionOrder")
    if HomeSectionOrder.objects.filter(section=SECTION).exists():
        return
    last = HomeSectionOrder.objects.order_by("-order").first()
    HomeSectionOrder.objects.create(
        section=SECTION,
        order=(last.order + 1) if last else 0,
        is_visible=True,
    )


def drop_row(apps, schema_editor):
    HomeSectionOrder = apps.get_model("content", "HomeSectionOrder")
    HomeSectionOrder.objects.filter(section=SECTION).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("content", "0047_announcement_caption"),
    ]

    operations = [
        migrations.RunPython(add_row, drop_row),
    ]
