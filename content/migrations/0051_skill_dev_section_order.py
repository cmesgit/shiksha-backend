"""Give the "Learn a skill from someone who does it" homepage band a
HomeSectionOrder row (design_handoff_homepage_v5 §3.4, Phase 1).

Same reasoning as 0039_ticker_band_section_order.py / 0048_download_app
_section_order.py: adding a value to `HomeSection` does not create the
ordering row that makes it real — the public endpoint only ever returns
rows that exist, and the admin `reorder` action validates its payload
against the existing row set, so a section with no row here is invisible
everywhere until one exists.

Appended last, not slotted in, for the same reason as those two: its
position on an already-arranged homepage is an admin's decision, and
inserting it mid-list would silently renumber every section below it.
v5 Phase 5/9 moves it (and reorders the rest of the homepage) through the
Content Studio page editor once `SkillDevBand.jsx` actually exists.

`is_visible=True`: the band ships real, static copy the moment the
frontend component lands (Phase 5) — same reasoning as download_app, not
ticker_band (no "renders nothing until configured" gap).
"""
from django.db import migrations

SECTION = "skill_dev"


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
        ("content", "0050_alter_homecontentblock_section_and_more"),
    ]

    operations = [
        migrations.RunPython(add_row, drop_row),
    ]
