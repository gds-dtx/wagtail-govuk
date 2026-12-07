"""The content index's jobs become admin jobs, which also run the catalogue and pages imports."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("govuk", "0111_harvest_version"),
        ("wagtailcore", "0096_referenceindex_referenceindex_source_object_and_more"),
    ]

    operations = [
        migrations.RenameModel(old_name="IndexJob", new_name="AdminJob"),
        migrations.AlterModelOptions(
            name="adminjob",
            options={"ordering": ["-started_at"], "verbose_name": "admin job"},
        ),
        migrations.AlterField(
            model_name="adminjob",
            name="kind",
            field=models.CharField(
                choices=[
                    ("harvest", "Harvest external sources"),
                    ("rebuild", "Rebuild the index"),
                    ("embed", "Embed new text"),
                    ("catalogue_import", "Import a catalogue"),
                    ("pages_import", "Import pages"),
                ],
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="adminjob",
            name="lane",
            # Every job so far was the content index's.
            field=models.CharField(db_index=True, default="index", max_length=100),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="adminjob",
            name="payload",
            field=models.BinaryField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="adminjob",
            name="target_page",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="wagtailcore.page",
            ),
        ),
        migrations.AddField(
            model_name="adminjob",
            name="site",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="wagtailcore.site",
            ),
        ),
    ]
