from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("global_settings", "0022_globalsettings_collaboration_control_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="globalsettings",
            name="collaboration_transfers_enabled",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Shiksha Remote: private file sending inside a meeting (RC-017). "
                    "Needs collaboration_bindings_enabled too. While off, nobody can "
                    "offer, accept or start a file; a send already under way can "
                    "still be cancelled and still gets its receipt recorded. Ships "
                    "OFF until the release gate."
                ),
            ),
        ),
    ]
