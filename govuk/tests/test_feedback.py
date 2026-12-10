"""Feedback: the /feedback form Settings > Feedback builds, its admin listing, and the "Is this page useful?" prompt.

Each prompt answer is logged and stored as a PageUsefulnessVote row, which the
admin "Page usefulness" report reads and a command prunes.
"""

import importlib
from contextlib import contextmanager
from datetime import timedelta
from io import StringIO
from unittest.mock import call, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import clear_url_caches, reverse, set_urlconf
from django.utils import timezone
from wagtail import hooks
from wagtail.models import Site

from govuk.models import (
    CustomiseSettings,
    Feedback,
    FeedbackSettings,
    PageUsefulnessVote,
)
from govuk.tests.helpers import feature_flags, publish_page


def _feedback_flags(enabled: bool) -> dict[str, bool]:
    return {"FEEDBACK": enabled}


def _reload_project_urls():
    from govuk import urls as project_urls

    importlib.reload(project_urls)
    clear_url_caches()
    set_urlconf(None)


@contextmanager
def _with_feedback_feature(enabled: bool):
    # The /feedback route is added at import time, so the URLconf is rebuilt.
    with override_settings(FEATURE_FLAGS=_feedback_flags(enabled)):
        _reload_project_urls()
        yield
    _reload_project_urls()


def _reload_hooks():
    import govuk.wagtail_hooks as hooks_module

    return importlib.reload(hooks_module)


def _switch_on_prompt(site, **overrides) -> CustomiseSettings:
    customise = CustomiseSettings.for_site(site)
    customise.show_page_feedback_prompt = True
    for name, value in overrides.items():
        setattr(customise, name, value)
    customise.save()
    return customise


def _vote(site, answer="yes", path="/job-grades/", *, created_at=None) -> PageUsefulnessVote:
    vote = PageUsefulnessVote.objects.create(answer=answer, path=path, site=site)
    if created_at is not None:
        PageUsefulnessVote.objects.filter(pk=vote.pk).update(created_at=created_at)
    return vote


def _question(kind, question, **values):
    value = {"question": question, "hint": "", "mandatory": False, "error_message": "", **values}
    if kind in ("dropdown", "radios", "checkboxes"):
        value.setdefault("options", ["Yes", "No"])
    return (kind, value)


def _feedback_settings(*questions, **values) -> FeedbackSettings:
    feedback_settings = FeedbackSettings.for_site(Site.objects.get(is_default_site=True))
    feedback_settings.questions = list(questions) or [_question("comments", "Comments", mandatory=True)]
    for name, value in values.items():
        setattr(feedback_settings, name, value)
    feedback_settings.save()
    return feedback_settings


def _field_names(feedback_settings) -> dict[str, str]:
    """Each question's form field name, by its question."""
    return {
        child.value["question"]: f"q-{child.id}"
        for child in feedback_settings.questions
        if child.block_type != "information"
    }


IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


class _FeedbackTestCase(TestCase):
    def setUp(self):
        cache.clear()  # the rate limit's counts
        self.user = get_user_model().objects.create_user(
            username="feedback-user",
            first_name="Jamie",
            last_name="Example",
            email="jamie@example.gov.uk",
            password="unused-password",
        )

    def post(self, data, path="/feedback/", **extra):
        with _with_feedback_feature(True):
            return self.client.post(path, data, **extra)

    def get(self, path="/feedback/", **extra):
        with _with_feedback_feature(True):
            return self.client.get(path, **extra)


class FeedbackViewTests(_FeedbackTestCase):
    def test_the_page_is_not_found_with_the_flag_off_or_no_questions(self):
        with _with_feedback_feature(False):
            self.assertEqual(self.client.get("/feedback/").status_code, 404)
        self.assertEqual(self.get().status_code, 404)

    def test_with_sign_in_required_a_signed_out_reader_is_asked_to_sign_in_and_brought_back(self):
        _feedback_settings()
        for path, sign_in in (
            ("/feedback/", "/login/?next=%2Ffeedback%2F"),
            ("/feedback", "/login/?next=%2Ffeedback"),
            ("/feedback/?referrer=%2Fsearch%2F", "/login/?next=%2Ffeedback%2F%3Freferrer%3D%252Fsearch%252F"),
        ):
            with self.subTest(path):
                response = self.get(path)

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "You need to sign in before you can send feedback.")
                self.assertContains(response, sign_in)
                self.assertContains(response, '<div class="govuk-grid-column-two-thirds">')

        self.post({"q-x": "Hello"})
        self.assertFalse(Feedback.objects.exists())

    def test_each_kind_of_question_is_drawn_with_the_design_system_markup(self):
        feedback_settings = _feedback_settings(
            _question("text", "Your team", hint="For example, Digital"),
            _question("comments", "Your comments"),
            _question("dropdown", "How often", options=["Daily", "Weekly"]),
            _question("radios", "Was it easy", options=["Yes", "No"]),
            _question("checkboxes", "What did you use", options=["Search", "Roles", "Skills"]),
        )
        names = _field_names(feedback_settings)
        self.client.force_login(self.user)

        response = self.get()

        team, comments, often, easy, used = (names[q] for q in names)
        self.assertContains(
            response,
            f'<input class="govuk-input" id="id_{team}" name="{team}" type="text" value=""'
            f' aria-describedby="feedback-hint id_{team}-hint">',
            html=True,
        )
        self.assertContains(response, f'<div class="govuk-hint" id="id_{team}-hint">For example, Digital</div>')
        self.assertContains(
            response,
            f'<textarea class="govuk-textarea" id="id_{comments}" name="{comments}" rows="5"></textarea>',
            html=True,
        )
        self.assertContains(response, f'name="{often}"')
        self.assertContains(response, '<option value="Weekly" >Weekly</option>')
        self.assertContains(response, '<div class="govuk-radios" data-module="govuk-radios">')
        self.assertContains(
            response,
            f'<input class="govuk-radios__input" id="id_{easy}" name="{easy}" type="radio" value="Yes">',
            html=True,
        )
        self.assertContains(response, f'id="id_{easy}-2"')
        self.assertContains(response, '<h2 class="govuk-fieldset__heading">Was it easy</h2>')
        self.assertContains(response, f'id="id_{used}-3"')
        self.assertContains(response, 'type="checkbox"', count=3)

    def test_a_submission_stores_each_question_as_asked_and_its_answer(self):
        feedback_settings = _feedback_settings(
            _question("text", "Your team"),
            _question("radios", "Was it easy", options=["Yes", "No"]),
            _question("checkboxes", "What did you use", options=["Search", "Roles", "Skills"]),
            _question("comments", "Anything else"),
        )
        names = _field_names(feedback_settings)
        self.client.force_login(self.user)

        response = self.post(
            {
                names["Your team"]: "  Digital  ",
                names["Was it easy"]: "No",
                names["What did you use"]: ["Search", "Skills"],
                "referrer": "https://example.gov.uk/search/?query=test",
            },
            path="/feedback",
            HTTP_USER_AGENT=IPHONE,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/feedback/?submitted=1")
        feedback = Feedback.objects.get()
        self.assertEqual(
            [(a["question"], a["answer"]) for a in feedback.answers],
            [
                ("Your team", "Digital"),
                ("Was it easy", "No"),
                ("What did you use", ["Search", "Skills"]),
                ("Anything else", ""),
            ],
        )
        self.assertEqual((feedback.name, feedback.email, feedback.user), ("Jamie Example", "jamie@example.gov.uk", self.user))
        self.assertEqual(feedback.referrer, "https://example.gov.uk/search/?query=test")
        self.assertEqual((feedback.browser, feedback.is_mobile), ("Safari", True))
        self.assertEqual(feedback.summary(), "Digital")

    def test_the_referrer_falls_back_to_the_header(self):
        feedback_settings = _feedback_settings()
        self.client.force_login(self.user)

        self.post(
            {_field_names(feedback_settings)["Comments"]: "Hello"},
            HTTP_REFERER="https://example.gov.uk/content/article/",
        )

        self.assertEqual(Feedback.objects.get().referrer, "https://example.gov.uk/content/article/")

    def test_a_required_question_left_blank_shows_its_error_and_keeps_the_other_answers(self):
        feedback_settings = _feedback_settings(
            _question("text", "Your team", mandatory=True, error_message="Enter your team"),
            _question("radios", "Was it easy", mandatory=True),
            _question("comments", "Anything else"),
        )
        names = _field_names(feedback_settings)
        self.client.force_login(self.user)

        response = self.post({names["Anything else"]: "Kept"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<a href="#id_{names["Your team"]}">Enter your team</a>', html=True)
        self.assertContains(response, f'<a href="#id_{names["Was it easy"]}">Select an option</a>', html=True)
        self.assertContains(response, "govuk-input--error")
        self.assertContains(response, f'aria-describedby="id_{names["Your team"]}-error"')
        self.assertContains(response, "Anything else (optional)")
        self.assertContains(response, ">Kept</textarea>")
        self.assertFalse(Feedback.objects.exists())

    def test_an_answer_not_on_the_list_is_refused(self):
        feedback_settings = _feedback_settings(_question("radios", "Was it easy", mandatory=True))
        self.client.force_login(self.user)

        response = self.post({_field_names(feedback_settings)["Was it easy"]: "Maybe"})

        self.assertContains(response, "Select an option from the list")
        self.assertFalse(Feedback.objects.exists())

    def test_information_is_shown_between_the_questions_and_is_not_an_answer(self):
        feedback_settings = _feedback_settings(
            _question("comments", "What works well?"),
            ("information", '<h2 data-block-key="a">About you</h2><p data-block-key="b">This part is <b>optional</b>.</p>'),
            _question("text", "Your team"),
        )
        names = _field_names(feedback_settings)
        self.client.force_login(self.user)

        html = self.get().content.decode()
        response = self.post({names["What works well?"]: "Search"})

        self.assertLess(html.index("What works well?"), html.index("About you"))
        self.assertLess(html.index("About you"), html.index("Your team"))
        self.assertIn('<div class="rich-text-content"><h2 data-block-key="a">About you</h2>', html)
        self.assertIn("<b>optional</b>", html)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            [a["question"] for a in Feedback.objects.get().answers], ["What works well?", "Your team"]
        )

    def test_a_form_of_information_alone_is_not_found(self):
        _feedback_settings(("information", "<p>Nothing to ask.</p>"))

        self.assertEqual(self.get().status_code, 404)

    def test_blank_and_repeated_options_are_dropped_and_a_choice_with_none_is_not_asked(self):
        _feedback_settings(
            _question("radios", "Was it easy", options=["Yes", " ", "Yes", "No"]),
            _question("dropdown", "Nothing to choose", options=["", " "]),
            _question("comments", "Anything else"),
        )
        self.client.force_login(self.user)

        response = self.get()

        self.assertContains(response, 'type="radio"', count=2)
        self.assertNotContains(response, "Nothing to choose")


class FeedbackOptionalQuestionsTests(_FeedbackTestCase):
    """When every question is optional, and "Require at least one answer"."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.feedback_settings = _feedback_settings(
            _question("comments", "After using this website, what do you think is working well?"),
            _question("comments", "What do you think could be improved or isn’t currently working well?"),
            _question("checkboxes", "Which parts did you use?", options=["Roles", "Skills"]),
        )
        self.names = list(_field_names(self.feedback_settings).values())

    def test_the_page_says_one_answer_is_enough(self):
        response = self.get()

        self.assertContains(response, "Answer at least one question. You can leave any of the others blank.")
        self.assertContains(response, '<div class="govuk-grid-column-two-thirds">')
        self.assertContains(response, 'aria-describedby="feedback-hint"')
        self.assertNotContains(response, "(optional)")

    def test_no_answers_is_refused(self):
        response = self.post({self.names[0]: "  ", self.names[1]: ""})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<a href="#id_{self.names[0]}">Answer at least one question</a>', html=True)
        self.assertContains(response, '<p class="govuk-error-message" id="feedback-error">')
        self.assertContains(response, 'aria-describedby="feedback-hint feedback-error"')
        self.assertFalse(Feedback.objects.exists())

    def test_one_answer_is_enough_and_a_ticked_box_counts(self):
        for data in ({self.names[1]: "The search"}, {self.names[2]: ["Skills"]}):
            with self.subTest(data):
                Feedback.objects.all().delete()
                self.assertEqual(self.post(data).status_code, 302)
                self.assertEqual(Feedback.objects.count(), 1)

    def test_with_the_rule_off_every_question_says_optional_and_nothing_is_needed(self):
        self.feedback_settings.require_an_answer = False
        self.feedback_settings.save()

        page = self.get()
        response = self.post({})

        self.assertNotContains(page, "Answer at least one question")
        self.assertContains(page, "(optional)", count=3)
        self.assertEqual(response.status_code, 302)

    def test_a_lone_optional_question_is_simply_required(self):
        feedback_settings = _feedback_settings(_question("comments", "Your comments"))

        page = self.get()
        response = self.post({})

        self.assertNotContains(page, "Answer at least one question")
        self.assertNotContains(page, "(optional)")
        name = _field_names(feedback_settings)["Your comments"]
        self.assertContains(response, f'<a href="#id_{name}">Enter an answer</a>', html=True)


class FeedbackSignInTests(_FeedbackTestCase):
    """Settings > Feedback's "Who can send feedback", the honeypot and the rate limit."""

    def setUp(self):
        super().setUp()
        self.name = _field_names(_feedback_settings())["Comments"]

    def _sign_in(self, value):
        feedback_settings = FeedbackSettings.for_site(Site.objects.get(is_default_site=True))
        feedback_settings.sign_in = value
        feedback_settings.save()

    def test_with_sign_in_optional_a_signed_out_reader_sends_anonymous_feedback(self):
        self._sign_in(FeedbackSettings.SignIn.OPTIONAL)

        page = self.get()
        response = self.post({self.name: "Hello"})

        self.assertContains(page, "Your feedback will be anonymous.")
        self.assertContains(page, 'href="/login/?next=%2Ffeedback%2F"')
        self.assertNotContains(page, "Send my feedback anonymously")
        self.assertEqual(response.status_code, 302)
        feedback = Feedback.objects.get()
        self.assertIsNone(feedback.user)
        self.assertEqual((feedback.name, feedback.email, feedback.sender()), ("", "", "Anonymous"))

    def test_with_sign_in_optional_a_signed_in_reader_chooses(self):
        self._sign_in(FeedbackSettings.SignIn.OPTIONAL)
        self.client.force_login(self.user)
        for anonymous, expected_user, expected_name in (("on", None, ""), (None, self.user, "Jamie Example")):
            with self.subTest(anonymous=anonymous):
                Feedback.objects.all().delete()
                data = {self.name: "Hello"}
                if anonymous:
                    data["anonymous"] = anonymous
                page = self.get()
                self.post(data)

                self.assertContains(page, "Send my feedback anonymously")
                self.assertContains(page, "Signed in as")
                feedback = Feedback.objects.get()
                self.assertEqual((feedback.user, feedback.name), (expected_user, expected_name))

    def test_always_anonymous_records_no_one_even_when_signed_in(self):
        self._sign_in(FeedbackSettings.SignIn.ANONYMOUS)
        self.client.force_login(self.user)

        page = self.get()
        self.post({self.name: "Hello"})

        self.assertContains(page, "Your feedback is anonymous.")
        self.assertNotContains(page, "Signed in as")
        self.assertNotContains(page, "Send my feedback anonymously")
        feedback = Feedback.objects.get()
        self.assertIsNone(feedback.user)
        self.assertEqual((feedback.name, feedback.email), ("", ""))

    def test_a_filled_honeypot_looks_sent_but_saves_nothing(self):
        self._sign_in(FeedbackSettings.SignIn.ANONYMOUS)

        page = self.get()
        response = self.post({self.name: "Buy now", "website": "https://spam.example"})

        self.assertContains(page, 'name="website"')
        self.assertEqual(response["Location"], "/feedback/?submitted=1")
        self.assertFalse(Feedback.objects.exists())

    @override_settings(FEEDBACK_RATE_LIMIT_PER_HOUR=2)
    def test_posts_over_the_hourly_limit_are_refused_keeping_what_was_written(self):
        self._sign_in(FeedbackSettings.SignIn.ANONYMOUS)

        statuses = [self.post({self.name: f"Note {n}"}).status_code for n in range(2)]
        response = self.post({self.name: "Note 3"})

        self.assertEqual(statuses, [302, 302])
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, "You have sent a lot of feedback recently.", status_code=429)
        self.assertContains(response, ">Note 3</textarea>", status_code=429)
        self.assertEqual(Feedback.objects.count(), 2)


class FeedbackAdminTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin", "admin@example.gov.uk", "unused"))
        self.feedback = Feedback.objects.create(
            answers=[
                {"id": "a", "question": "What is missing?", "answer": ""},
                {"id": "b", "question": "Which parts?", "answer": ["Roles", "Skills"]},
                {"id": "c", "question": "Anything else?", "answer": "A contacts list\nand <b>more</b>"},
            ]
        )

    def test_the_listing_shows_who_sent_it_and_its_first_answer(self):
        response = self.client.get("/admin/snippets/govuk/feedback/")

        self.assertContains(response, "Anonymous")
        self.assertContains(response, "Roles, Skills")

    def test_the_listing_searches_the_answers(self):
        Feedback.objects.create(name="Other", answers=[{"id": "a", "question": "Q", "answer": "Unrelated"}])

        response = self.client.get("/admin/snippets/govuk/feedback/", {"q": "contacts"})

        self.assertContains(response, "Anonymous")
        self.assertNotContains(response, "Unrelated")

    def test_the_inspect_view_shows_each_question_and_answer_escaped(self):
        response = self.client.get(f"/admin/snippets/govuk/feedback/inspect/{self.feedback.pk}/")

        self.assertContains(response, "What is missing?")
        self.assertContains(response, "A contacts list<br>and &lt;b&gt;more&lt;/b&gt;")

    def test_the_csv_export_has_the_answers(self):
        response = self.client.get("/admin/snippets/govuk/feedback/", {"export": "csv"})
        content = b"".join(response.streaming_content).decode() if response.streaming else response.content.decode()

        self.assertIn("Which parts?", content)
        self.assertIn("Roles, Skills", content)

    def test_the_settings_page_offers_every_kind_of_question(self):
        site = Site.objects.get(is_default_site=True)

        response = self.client.get(f"/admin/settings/govuk/feedbacksettings/{site.pk}/")

        self.assertEqual(response.status_code, 200)
        for label in (
            "Text box",
            "Comments box",
            "Dropdown",
            "Radio buttons",
            "Checkboxes",
            "Information",
            "Anyone: always anonymous",
        ):
            self.assertContains(response, label)


class FeedbackWagtailHooksTests(SimpleTestCase):
    def test_the_feedback_snippet_is_registered_only_with_the_flag_on(self):
        for enabled in (True, False):
            with (
                self.subTest(enabled=enabled),
                override_settings(FEATURE_FLAGS=_feedback_flags(enabled)),
                patch("wagtail.snippets.models.register_snippet") as mock_register_snippet,
            ):
                hooks_module = _reload_hooks()
                expected = [call(hooks_module.GovukTagViewSet), call(hooks_module.ExternalContentItemViewSet)]
                if enabled:
                    expected.append(call(hooks_module.FeedbackViewSet))

                mock_register_snippet.assert_has_calls(expected)
                self.assertEqual(mock_register_snippet.call_count, len(expected))
                if not enabled:
                    self.assertNotIn(call(hooks_module.FeedbackViewSet), mock_register_snippet.mock_calls)
            _reload_hooks()

    def test_the_title_links_to_the_inspect_view_falling_back_to_edit(self):
        hooks_module = _reload_hooks()
        for inspect_url, expected in (("/inspect/123/", "/inspect/123/"), (None, "/edit/123/")):
            with self.subTest(inspect_url=inspect_url):
                index_view = hooks_module.FeedbackIndexView(model=Feedback, list_display=["name"])
                index_view.get_inspect_url = lambda obj, url=inspect_url: url
                index_view.get_edit_url = lambda obj: "/edit/123/"

                title_column = index_view._get_title_column("name")
                link_url = title_column.get_link_url(Feedback(name="Example"), {})

                self.assertEqual(link_url, expected)


@override_settings(FEATURE_FLAGS=feature_flags(skills=True))
class PageFeedbackPromptTests(TestCase):
    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        self.url = publish_page("Job grades", "<p>The grades.</p>").url

    def _opening_tag(self, html, marker, tag):
        start = html.index(marker)
        return html[html.rfind(f"<{tag}", 0, start) : html.index(">", start)]

    def test_the_prompt_is_off_until_a_site_switches_it_on(self):
        """Every site on the platform shares this template; only the framework asked for the prompt."""
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Is this page useful?")
        self.assertNotContains(response, 'id="page-feedback"')

    def test_the_prompt_is_a_form_with_a_yes_and_a_no(self):
        """Real submit buttons in a real form, so it works before any script runs."""
        _switch_on_prompt(self.site)

        response = self.client.get(self.url)

        self.assertContains(response, "Is this page useful?")
        self.assertContains(response, f'action="{reverse("page_feedback")}"')
        self.assertContains(response, 'name="answer"', count=2)
        self.assertContains(response, 'value="yes"')
        self.assertContains(response, 'value="no"')
        self.assertContains(response, 'name="page" value="/job-grades/"')
        self.assertContains(response, "csrfmiddlewaretoken")

    def test_each_button_is_announced_with_the_question(self):
        """A bare "Yes" or "No" says nothing on its own.

        The question travels with each answer as visually hidden text, while the
        visible label stays exactly "Yes" (WCAG 2.5.3 Label in Name).
        """
        _switch_on_prompt(self.site)

        response = self.client.get(self.url)

        for word in ("Yes", "No"):
            self.assertContains(
                response,
                f'<span class="govuk-visually-hidden">Is this page useful: </span>{word}</button>',
            )

    def test_the_thank_you_shows_after_a_post_without_javascript(self):
        """The view redirects back with ?page_feedback=sent, and the template does what the script would."""
        _switch_on_prompt(self.site)

        response = self.client.get(self.url + "?page_feedback=sent")
        html = response.content.decode("utf-8")

        self.assertIn("hidden", self._opening_tag(html, "js-prompt-questions", "form"))
        self.assertNotIn("hidden", self._opening_tag(html, "js-prompt-success", "div"))
        self.assertContains(response, "Thank you for your feedback")
        self.assertContains(response, 'href="/feedback"')

    def test_the_thank_you_is_hidden_until_someone_answers(self):
        _switch_on_prompt(self.site)

        html = self.client.get(self.url).content.decode("utf-8")

        self.assertIn("hidden", self._opening_tag(html, "js-prompt-success", "div"))

    def test_the_follow_up_wording_and_link_come_from_the_site_settings(self):
        _switch_on_prompt(
            self.site,
            page_feedback_more_url="https://example.gov.uk/survey",
            page_feedback_more_intro="A sentence of our own.",
            page_feedback_more_link_text="Tell us more",
        )

        response = self.client.get(self.url + "?page_feedback=sent")

        self.assertContains(response, 'href="https://example.gov.uk/survey"')
        self.assertContains(response, "A sentence of our own.")
        self.assertContains(response, "Tell us more")

    def test_an_error_page_does_not_ask_whether_it_was_useful(self):
        _switch_on_prompt(self.site)

        response = self.client.get("/no-such-page/")

        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, "Is this page useful?", status_code=404)


@override_settings(FEATURE_FLAGS=feature_flags(skills=True))
class PageFeedbackViewTests(TestCase):
    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        _switch_on_prompt(self.site)
        self.url = reverse("page_feedback")

    def test_only_post_is_accepted(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_a_site_without_the_prompt_has_no_endpoint(self):
        customise = CustomiseSettings.for_site(self.site)
        customise.show_page_feedback_prompt = False
        customise.save()

        response = self.client.post(self.url, {"answer": "yes", "page": "/"})

        self.assertEqual(response.status_code, 404)

    def test_only_yes_or_no_is_an_answer(self):
        response = self.client.post(self.url, {"answer": "maybe", "page": "/"})

        self.assertEqual(response.status_code, 400)

    def test_the_answer_is_recorded_and_the_reader_sent_back(self):
        """The log line and the stored row are both the server-side record."""
        with self.assertLogs("govuk.page_feedback", level="INFO") as logs:
            response = self.client.post(self.url, {"answer": "Yes", "page": "/job-grades/"})

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response["Location"], "/job-grades/?page_feedback=sent#page-feedback")
        self.assertEqual(len(logs.records), 1)
        record = logs.records[0]
        self.assertEqual(record.getMessage(), "Page feedback")
        self.assertEqual(record.page_feedback_answer, "yes")
        self.assertEqual(record.page_feedback_path, "/job-grades/")
        self.assertEqual(record.site_hostname, self.site.hostname)

        vote = PageUsefulnessVote.objects.get()
        self.assertEqual(vote.answer, "yes")
        self.assertEqual(vote.path, "/job-grades/")
        self.assertEqual(vote.site, self.site)

    def test_a_background_post_gets_no_content_and_no_redirect(self):
        response = self.client.post(
            self.url, {"answer": "no", "page": "/job-grades/"}, HTTP_X_REQUESTED_WITH="fetch"
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")

    def test_a_page_value_that_is_not_a_local_path_goes_back_to_the_root(self):
        """The path is visitor input, so it cannot become an open redirect."""
        for value in (
            "https://evil.example/x",
            "//evil.example",
            "javascript:alert(1)",
            "/ok\r\nSet-Cookie: x=y",
            "job-grades",
            "",
        ):
            with self.subTest(value=value):
                response = self.client.post(self.url, {"answer": "yes", "page": value})
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response["Location"], "/?page_feedback=sent#page-feedback")

    def test_a_query_string_or_fragment_on_the_page_is_dropped(self):
        response = self.client.post(self.url, {"answer": "yes", "page": "/job-grades/?x=1#frag"})

        self.assertEqual(response["Location"], "/job-grades/?page_feedback=sent#page-feedback")

    def test_the_form_is_protected_against_cross_site_posts(self):
        response = Client(enforce_csrf_checks=True).post(self.url, {"answer": "yes", "page": "/"})

        self.assertEqual(response.status_code, 403)


class PageUsefulnessReportTests(TestCase):
    """The admin "Page usefulness" report: yes/no per path, pooled across sites."""

    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        self.other_site = Site.objects.create(
            hostname="other.example.gov.uk", port=443, root_page=self.site.root_page
        )
        self.url = reverse("govuk_page_usefulness_report")
        self.admin_user = get_user_model().objects.create_superuser(
            username="admin-user", email="admin@example.gov.uk", password="unused-password"
        )
        self.client.force_login(self.admin_user)

    def _export_rows(self, **params):
        response = self.client.get(self.url, {"export": "csv", **params})
        self.assertEqual(response.status_code, 200)
        return [line for line in b"".join(response.streaming_content).decode().splitlines() if line]

    def _vote_ten_days_and_one_day_ago(self):
        now = timezone.now()
        _vote(self.site, created_at=now - timedelta(days=10))
        _vote(self.site, created_at=now - timedelta(days=1))
        return (now - timedelta(days=3)).date().isoformat()

    def test_counts_are_grouped_by_path_and_pooled_across_sites(self):
        _vote(self.site, "yes", "/job-grades/")
        _vote(self.other_site, "yes", "/job-grades/")
        _vote(self.site, "no", "/job-grades/")
        _vote(self.site, "no", "/pay/")

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        rows = {row["path"]: row for row in response.context["object_list"]}
        self.assertEqual(rows["/job-grades/"]["yes_count"], 2)
        self.assertEqual(rows["/job-grades/"]["no_count"], 1)
        self.assertEqual(rows["/job-grades/"]["total"], 3)
        self.assertEqual(rows["/pay/"]["yes_count"], 0)
        self.assertEqual(rows["/pay/"]["no_count"], 1)

    def test_the_date_filter_narrows_the_counts(self):
        since = self._vote_ten_days_and_one_day_ago()

        response = self.client.get(self.url, {"created_at_from": since})

        rows = {row["path"]: row for row in response.context["object_list"]}
        self.assertEqual(rows["/job-grades/"]["total"], 1)

    def test_the_export_has_one_row_per_vote_with_page_answer_and_time(self):
        _vote(self.site, "yes", "/job-grades/")
        _vote(self.site, "no", "/job-grades/")
        _vote(self.site, "yes", "/pay/")

        rows = self._export_rows()

        # One header row plus one row per vote (not one aggregated row per page).
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0], "Page,Answer,Time")
        self.assertEqual(sum("/job-grades/" in row for row in rows[1:]), 2)
        self.assertEqual(sum("/pay/" in row for row in rows[1:]), 1)
        self.assertEqual(sum(",Yes," in row for row in rows[1:]), 2)
        self.assertEqual(sum(",No," in row for row in rows[1:]), 1)

    def test_the_date_filter_narrows_the_export(self):
        since = self._vote_ten_days_and_one_day_ago()

        # Header plus the single in-range vote.
        self.assertEqual(len(self._export_rows(created_at_from=since)), 2)

    def test_the_menu_item_is_at_the_top_of_the_reports_menu(self):
        items = [fn() for fn in hooks.get_hooks("register_reports_menu_item")]
        ours = next(item for item in items if item.name == "page-usefulness")
        self.assertEqual(ours.url, self.url)
        # Built-in reports start at order 700, so ours must sort before them.
        self.assertLess(ours.order, 700)

    def test_it_requires_admin_access(self):
        self.client.logout()
        self.assertNotEqual(self.client.get(self.url).status_code, 200)


class PrunePageUsefulnessVotesTests(TestCase):
    """The prune_page_usefulness_votes command keeps the votes table bounded."""

    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)

    def _vote(self, days_ago):
        return _vote(self.site, created_at=timezone.now() - timedelta(days=days_ago))

    def test_old_votes_are_deleted_and_recent_ones_kept(self):
        old = self._vote(days_ago=400)
        recent = self._vote(days_ago=10)

        call_command("prune_page_usefulness_votes", "--days", "365", stdout=StringIO())

        self.assertFalse(PageUsefulnessVote.objects.filter(pk=old.pk).exists())
        self.assertTrue(PageUsefulnessVote.objects.filter(pk=recent.pk).exists())

    def test_days_zero_clears_everything(self):
        self._vote(days_ago=1)

        call_command("prune_page_usefulness_votes", "--days", "0", stdout=StringIO())

        self.assertEqual(PageUsefulnessVote.objects.count(), 0)
