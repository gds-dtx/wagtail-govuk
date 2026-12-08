"""An external entry's source as pages: harvested text by address, and listed parts.

Copies each harvested page's text into ``sections``; 0109 drops ``markdown``
(Postgres will not alter a table in the transaction that changed its rows).
"""

import wagtail.fields
from django.db import migrations, models


def copy_markdown(apps, schema_editor):
    HarvestedSource = apps.get_model("govuk", "HarvestedSource")
    sources = list(HarvestedSource.objects.exclude(markdown=""))
    for source in sources:
        source.sections = [{"url": source.fetched_url or source.url, "title": "", "markdown": source.markdown}]
        # Else an unchanged page answers 304 and its children are never read.
        source.etag = source.last_modified = ""
    HarvestedSource.objects.bulk_update(sources, ["sections", "etag", "last_modified"], batch_size=200)
    missing = HarvestedSource.objects.exclude(markdown="").filter(sections=[]).count()
    if missing:
        raise RuntimeError(f"{missing} harvested sources lost their text.")


def copy_sections_back(apps, schema_editor):
    HarvestedSource = apps.get_model("govuk", "HarvestedSource")
    sources = list(HarvestedSource.objects.exclude(sections=[]))
    for source in sources:
        source.markdown = "\n\n".join(section.get("markdown") or "" for section in source.sections)
    HarvestedSource.objects.bulk_update(sources, ["markdown"], batch_size=200)


class Migration(migrations.Migration):

    dependencies = [
        ('govuk', '0107_cookie_and_analytics_settings'),
    ]

    operations = [
        migrations.AddField(
            model_name='contententryexternalpage',
            name='source_parts',
            field=wagtail.fields.StreamField([('part', 2)], blank=True, block_lookup={0: ('wagtail.blocks.URLBlock', (), {'label': 'Address'}), 1: ('wagtail.blocks.CharBlock', (), {'help_text': "Leave blank for the page's own title.", 'max_length': 120, 'required': False}), 2: ('wagtail.blocks.StructBlock', [[('url', 0), ('title', 1)]], {})}, help_text="Other pages whose text belongs to this entry, such as the points of a code of practice. GOV.UK's attachments, collections and Service Manual guides are found without listing them.", verbose_name='Parts'),
        ),
        migrations.AddField(
            model_name='harvestedsource',
            name='children',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='harvestedsource',
            name='sections',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='indexedchunk',
            name='page_title',
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name='indexedchunk',
            name='url',
            field=models.URLField(blank=True, max_length=500),
        ),
        migrations.RunPython(copy_markdown, copy_sections_back),
    ]
