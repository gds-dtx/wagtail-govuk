import django.db.models.deletion
import wagtail.fields
from django.db import migrations, models


TYPE_LABELS = {
    "correction": "Correction",
    "feature_suggestion": "Feature suggestion",
    "bug_report": "Bug report",
    "content_request": "Content request",
    "general": "General feedback",
    "other": "Other",
}


def forwards(apps, schema_editor):
    """Each response from the old fixed form becomes its two answers."""
    Feedback = apps.get_model("govuk", "Feedback")
    rows = list(Feedback.objects.all())
    for row in rows:
        row.answers = [
            {
                "id": "feedback_type",
                "question": "Type of feedback",
                "answer": TYPE_LABELS.get(row.feedback_type, row.feedback_type),
            },
            {"id": "comments", "question": "Comments", "answer": row.comments},
        ]
    Feedback.objects.bulk_update(rows, ["answers"], batch_size=500)
    unconverted = Feedback.objects.filter(answers=[]).count()
    if unconverted:
        raise RuntimeError(f"{unconverted} feedback rows were not given answers")


def backwards(apps, schema_editor):
    Feedback = apps.get_model("govuk", "Feedback")
    types = {label: key for key, label in TYPE_LABELS.items()}
    rows = list(Feedback.objects.all())
    for row in rows:
        answers = {a.get("id"): a.get("answer") for a in row.answers}
        row.feedback_type = types.get(answers.get("feedback_type"), "general")
        row.comments = answers.get("comments") or "\n\n".join(
            f"{a.get('question')}: {a.get('answer')}" for a in row.answers if a.get("answer")
        )
    Feedback.objects.bulk_update(rows, ["feedback_type", "comments"], batch_size=500)


class Migration(migrations.Migration):
    """The fixed form's type and comments become the first answers; then their columns go.

    Postgres allows it in one transaction: the row update changes no foreign key,
    so no trigger events are left pending when the table is altered.
    """

    dependencies = [
        ('govuk', '0115_catalogue_sync_jobs'),
        ('wagtailcore', '0098_apitoken'),
    ]

    operations = [
        migrations.AddField(
            model_name='feedback',
            name='answers',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.CreateModel(
            name='FeedbackSettings',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('sign_in', models.CharField(choices=[('required', 'Signed-in users only'), ('optional', 'Anyone: signing in is optional'), ('anonymous', 'Anyone: always anonymous')], default='required', help_text='With signing in optional, signed-in users can still choose to send feedback anonymously. Anonymous feedback is stored without a name, email address or account.', max_length=20, verbose_name='Who can send feedback')),
                ('questions', wagtail.fields.StreamField([('text', 4), ('comments', 4), ('dropdown', 6), ('radios', 6), ('checkboxes', 8), ('information', 9)], blank=True, block_lookup={0: ('wagtail.blocks.CharBlock', (), {'max_length': 255}), 1: ('wagtail.blocks.CharBlock', (), {'help_text': 'Optional grey text under the question.', 'max_length': 500, 'required': False}), 2: ('wagtail.blocks.BooleanBlock', (), {'help_text': 'People must answer this question to send their feedback.', 'label': 'Required', 'required': False}), 3: ('wagtail.blocks.CharBlock', (), {'help_text': 'Shown when a required question is not answered. Leave blank for “Enter an answer”, or “Select an option” for a choice.', 'max_length': 255, 'required': False}), 4: ('wagtail.blocks.StructBlock', [[('question', 0), ('hint', 1), ('mandatory', 2), ('error_message', 3)]], {}), 5: ('wagtail.blocks.ListBlock', (0,), {'min_num': 2}), 6: ('wagtail.blocks.StructBlock', [[('question', 0), ('hint', 1), ('mandatory', 2), ('error_message', 3), ('options', 5)]], {}), 7: ('wagtail.blocks.ListBlock', (0,), {'min_num': 1}), 8: ('wagtail.blocks.StructBlock', [[('question', 0), ('hint', 1), ('mandatory', 2), ('error_message', 3), ('options', 7)]], {}), 9: ('govuk.feedback.blocks.InformationBlock', (), {})}, help_text='The feedback page shows “Page not found” until it has at least one question.')),
                ('require_an_answer', models.BooleanField(default=True, help_text='When every question is optional, people must still answer one of them.', verbose_name='Require at least one answer')),
                ('site', models.OneToOneField(editable=False, on_delete=django.db.models.deletion.CASCADE, to='wagtailcore.site')),
            ],
            options={
                'verbose_name': 'Feedback',
                'verbose_name_plural': 'Feedback',
            },
        ),
        # A default, so a reverse migration can add the column back to existing rows.
        migrations.AlterField(
            model_name='feedback',
            name='comments',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.RunPython(forwards, backwards),
        migrations.RemoveField(
            model_name='feedback',
            name='comments',
        ),
        migrations.RemoveField(
            model_name='feedback',
            name='feedback_type',
        ),
    ]
