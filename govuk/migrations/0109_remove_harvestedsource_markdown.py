from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("govuk", "0108_source_parts"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="harvestedsource",
            name="markdown",
        ),
    ]
