from django import forms
from django.conf import settings
from django.db import models
from django.template.defaultfilters import linebreaksbr
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator
from wagtail.admin.panels import FieldPanel
from wagtail.contrib.settings.models import BaseSiteSetting
from wagtail.fields import StreamField

from govuk.feedback.blocks import FeedbackQuestionsBlock


def _answer_text(answer) -> str:
    return ", ".join(answer) if isinstance(answer, list) else (answer or "")


class Feedback(models.Model):
    """One response to /feedback: each question as it was asked, and its answer."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="feedback_entries",
    )
    name = models.CharField(max_length=255, blank=True)
    email = models.EmailField(blank=True)
    # [{"id", "question", "answer"}]; the answer is a list for checkboxes.
    answers = models.JSONField(default=list, blank=True)
    referrer = models.CharField(max_length=500, blank=True)
    browser = models.CharField(max_length=255, blank=True)
    is_mobile = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Feedback from {self.sender()}"

    def sender(self) -> str:
        if self.name:
            return self.name
        return "Unknown user" if self.user_id else "Anonymous"

    sender.short_description = "Name"

    def summary(self) -> str:
        text = next((_answer_text(a.get("answer")) for a in self.answers if a.get("answer")), "")
        return Truncator(text).chars(50)

    summary.short_description = "Feedback"

    def answers_text(self) -> str:
        return "\n\n".join(f"{a.get('question', '')}\n{_answer_text(a.get('answer')) or '-'}" for a in self.answers)

    answers_text.short_description = "Answers"

    def get_answers_display(self):
        return format_html(
            '<dl class="w-mb-0">{}</dl>',
            format_html_join(
                "",
                '<dt class="w-font-bold">{}</dt><dd class="w-mb-3">{}</dd>',
                (
                    (a.get("question", ""), linebreaksbr(_answer_text(a.get("answer")) or "-", autoescape=True))
                    for a in self.answers
                ),
            ),
        )


class FeedbackSettings(BaseSiteSetting):
    """Settings > Feedback: the questions /feedback asks, and who may answer.

    Registered in ``wagtail_hooks`` only with ``FEATURE_FEEDBACK``.
    """

    class SignIn(models.TextChoices):
        REQUIRED = "required", "Signed-in users only"
        OPTIONAL = "optional", "Anyone: signing in is optional"
        ANONYMOUS = "anonymous", "Anyone: always anonymous"

    sign_in = models.CharField(
        max_length=20,
        choices=SignIn.choices,
        default=SignIn.REQUIRED,
        verbose_name="Who can send feedback",
        help_text=(
            "With signing in optional, signed-in users can still choose to send feedback "
            "anonymously. Anonymous feedback is stored without a name, email address or account."
        ),
    )
    questions = StreamField(
        FeedbackQuestionsBlock(),
        blank=True,
        help_text="The feedback page shows “Page not found” until it has at least one question.",
    )
    require_an_answer = models.BooleanField(
        default=True,
        verbose_name="Require at least one answer",
        help_text="When every question is optional, people must still answer one of them.",
    )

    panels = [
        FieldPanel("sign_in", widget=forms.RadioSelect),
        FieldPanel("questions"),
        FieldPanel("require_an_answer"),
    ]

    class Meta:
        verbose_name = "Feedback"
        verbose_name_plural = "Feedback"


class PageUsefulnessVote(models.Model):
    """One reader's yes/no answer to "Is this page useful?".

    Stores no PII: just the answer, the page path it was given on, the site,
    and when. The answer is also written to the ``govuk.page_feedback`` log by
    ``page_feedback_view``; this row is the durable record the admin
    "Page usefulness" report reads. Rows are pruned by
    ``prune_page_usefulness_votes``.
    """

    ANSWERS = [("yes", "Yes"), ("no", "No")]

    answer = models.CharField(max_length=3, choices=ANSWERS)
    path = models.CharField(max_length=500, db_index=True)
    site = models.ForeignKey(
        "wagtailcore.Site",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.path} - {self.get_answer_display()}"

