""""Hero styling": the band of colour at the top of a page.

It replaced the body banners sites built in Raw HTML under a hidden hero, which
left every such page with two h1s. Blank, its options draw the plain band.
"""

import re

from django.core.exceptions import ValidationError
from django.test import TestCase
from wagtail.models import Site

from govuk.models import ContentPage, TagListingsPage
from govuk.models.pages import HeroStyle

ICON_SVG = '<svg viewBox="64 96 512 448"><path d="M256 128h128v96H256z"></path></svg>'
FIGURES = '<ul class="app-banner-stats"><li>14 rules</li></ul>'


class StyledHeroTests(TestCase):
    def setUp(self):
        self.root = Site.objects.get(is_default_site=True).root_page.specific

    def _publish(self, **fields) -> ContentPage:
        fields.setdefault("hero_intro", "<p>Connect what government needs.</p>")
        page = self.root.add_child(
            instance=ContentPage(
                title="Architecture", slug="architecture", hero_style=HeroStyle.STYLED, **fields
            )
        )
        page.save_revision().publish()
        return page

    def _get(self, page):
        response = self.client.get(page.url)
        self.assertEqual(response.status_code, 200)
        return response, response.content.decode()

    def test_the_title_is_the_one_h1_at_body_size_text(self):
        _, html = self._get(self._publish())

        self.assertEqual(html.count("<h1"), 1)
        self.assertIn(
            '<h1 class="hero__title govuk-heading-xl govuk-!-margin-bottom-4">Architecture</h1>',
            html,
        )
        self.assertIn('<div class="masthead__description govuk-body rich-text-content">', html)
        self.assertNotIn("govuk-body-l", html)

    def test_blank_options_draw_the_plain_band(self):
        _, html = self._get(self._publish())

        self.assertIn('<div class="masthead masthead--styled">', html)
        self.assertNotIn("masthead__icon", html)
        self.assertNotIn("masthead__html", html)
        self.assertNotIn(".masthead--", html)

    def test_the_colours_are_a_nonced_style_sheet(self):
        """The CSP blocks style attributes."""
        response, html = self._get(
            self._publish(hero_background_colour="#C0E3E0", hero_text_colour="--architecture-dark")
        )
        nonce = re.search(r'<style nonce="([^"]+)">\.masthead--', html).group(1)

        self.assertIn(f"'nonce-{nonce}'", response.headers["Content-Security-Policy"])
        self.assertIn(
            ".masthead--background-c0e3e0{background-color:#c0e3e0}"
            ".masthead--text-var-architecture-dark,"
            ".masthead--text-var-architecture-dark .masthead__row :not(a,a *)"
            "{color:var(--architecture-dark)}",
            html,
        )
        self.assertIn(
            "masthead masthead--styled masthead--background-c0e3e0 "
            "masthead--text-var-architecture-dark",
            html,
        )
        self.assertNotIn('style="', html)

    def test_classes_icon_and_html_are_drawn(self):
        _, html = self._get(
            self._publish(
                hero_css_classes="app-theme--architecture  extra",
                hero_icon_svg=ICON_SVG,
                hero_html=FIGURES,
            )
        )

        self.assertIn('class="masthead masthead--styled app-theme--architecture extra"', html)
        self.assertIn(
            '<div class="govuk-grid-column-one-third masthead__icon"><svg viewBox="64 96 512 448" '
            'xmlns="http://www.w3.org/2000/svg" fill="currentColor" width="80" height="80"',
            html,
        )
        self.assertIn(f'<div class="masthead__html rich-text-content">{FIGURES}</div>', html)

    def test_a_wagtail_icon_can_be_chosen(self):
        _, html = self._get(self._publish(hero_icon="doc-full"))

        self.assertIn('viewBox="0 0 16 16"', html)
        self.assertIn('width="80" height="80"', html)

    def test_stored_values_are_checked_when_drawn(self):
        """Saving validates them, but a row can be written without saving a page."""
        page = self._publish()
        ContentPage.objects.filter(pk=page.pk).update(
            hero_background_colour="red}body{display:none",
            hero_css_classes='x" onclick="alert(1)',
            hero_html="<script>alert(1)</script><p>Kept</p>",
            hero_icon_svg="<p>not a drawing</p>",
        )
        _, html = self._get(page)

        self.assertNotIn("display:none", html)
        self.assertNotIn("onclick", html)
        self.assertNotIn("<script>alert", html)
        self.assertIn('<div class="masthead__html rich-text-content"><p>Kept</p></div>', html)
        self.assertNotIn("masthead__icon", html)

    def test_the_options_only_change_hero_styling(self):
        for style in (HeroStyle.NONE, HeroStyle.COMBINED, HeroStyle.LARGE_TEXT):
            with self.subTest(style):
                page = self.root.add_child(
                    instance=ContentPage(
                        title="Other", slug=f"other-{style}", hero_style=style,
                        hero_html=FIGURES, hero_icon="doc-full", hero_background_colour="#000",
                    )
                )
                page.save_revision().publish()

                _, html = self._get(page)

                self.assertNotIn("app-banner-stats", html)
                self.assertNotIn("masthead--styled", html)

    def test_a_tag_listings_page_has_the_options_too(self):
        page = self.root.add_child(
            instance=TagListingsPage(
                title="Listings", slug="listings", hero_style=HeroStyle.STYLED, hero_html=FIGURES
            )
        )
        page.save_revision().publish()

        self.assertIn("masthead__html", self._get(page)[1])


class StyledHeroValidationTests(TestCase):
    def _clean(self, **fields) -> ContentPage:
        page = ContentPage(title="Architecture", **fields)
        page.clean()
        return page

    def _errors(self, **fields) -> set[str]:
        page = ContentPage(title="Architecture", slug="architecture", **fields)
        with self.assertRaises(ValidationError) as raised:
            page.clean_fields(exclude=["path", "depth"])
            page.clean()
        return set(raised.exception.message_dict)

    def test_saving_cleans_the_html_and_the_drawing(self):
        page = self._clean(
            hero_html="<p>Figures</p><script>x</script>",
            hero_icon_svg='<svg viewBox="0 0 1 1" onload="x"><path d="M0 0"/></svg>',
        )

        self.assertEqual(page.hero_html, "<p>Figures</p>")
        self.assertEqual(page.hero_icon_svg, '<svg viewBox="0 0 1 1"><path d="M0 0"></path></svg>')

    def test_what_is_refused(self):
        cases = (
            ("a Wagtail icon and a drawing", {"hero_icon": "doc-full", "hero_icon_svg": ICON_SVG}, "hero_icon_svg"),
            ("pasted markup that is not a drawing", {"hero_icon_svg": "<p>icon</p>"}, "hero_icon_svg"),
            ("a colour that is neither hex nor a property", {"hero_background_colour": "red"}, "hero_background_colour"),
            ("a text colour likewise", {"hero_text_colour": "12403c"}, "hero_text_colour"),
            ("something other than class names", {"hero_css_classes": 'a"b'}, "hero_css_classes"),
            ("an icon Wagtail does not have", {"hero_icon": "no-such-icon"}, "hero_icon"),
        )
        for what, fields, field in cases:
            with self.subTest(what):
                self.assertIn(field, self._errors(**fields))


class OnThisPageTests(TestCase):
    """Links under a styled hero to the body's h2s, which the page gives ids."""

    def setUp(self):
        self.root = Site.objects.get(is_default_site=True).root_page.specific

    def _html(self, body, **fields) -> str:
        fields = {"hero_style": HeroStyle.STYLED, "hero_on_this_page": True, **fields}
        page = self.root.add_child(
            instance=ContentPage(title="Community", slug="community", body=body, **fields)
        )
        page.save_revision().publish()
        response = self.client.get(page.url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _links(self, html) -> list[tuple[str, str]]:
        nav = re.search(r'(?s)<nav class="app-on-this-page.*?</nav>', html)
        return re.findall(r'href="#([^"]+)">([^<]*)</a>', nav.group(0)) if nav else []

    def test_every_h2_in_the_body_is_linked_in_order(self):
        html = self._html(
            [
                {"type": "text", "value": "<h2>Upcoming events</h2><p>Text</p><h3>Not this</h3>"},
                {"type": "raw_html", "value": '<h2 id="techx">TechX &amp; friends</h2><h2>Slack</h2>'},
                {
                    "type": "cards",
                    "value": {
                        "heading": "Find a community",
                        "cards": [{"type": "item", "id": "a", "value": {"title": "Slack", "image_fit": "cover"}}],
                    },
                },
                {"type": "text", "value": "<h2><b>Get</b> involved</h2>"},
            ]
        )

        self.assertEqual(
            self._links(html),
            [
                ("upcoming-events", "Upcoming events"),
                ("techx", "TechX &amp; friends"),
                ("slack", "Slack"),
                ("find-a-community", "Find a community"),
                ("get-involved", "Get involved"),
            ],
        )
        for heading in ('<h2 id="upcoming-events"', '<h2 id="techx"', '<h2 id="slack"', '<h2 id="get-involved"'):
            with self.subTest(heading):
                self.assertEqual(html.count(heading), 1)
        self.assertIn('<h2 class="govuk-heading-m" id="find-a-community">Find a community</h2>', html)

    def test_ids_are_never_shared(self):
        """Not with each other, an id written in Raw HTML, or one the page uses."""
        html = self._html(
            [
                {"type": "text", "value": "<h2>Events</h2><h2>Events</h2><h2>Main content</h2>"},
                {"type": "raw_html", "value": '<div id="events-2"></div>'},
            ]
        )

        self.assertEqual(
            [anchor for anchor, _text in self._links(html)],
            ["events", "events-3", "main-content-2"],
        )

    def test_card_titles_are_not_headings_of_the_page(self):
        html = self._html(
            [
                {"type": "text", "value": "<h2>Explore</h2>"},
                {
                    "type": "visual_cards",
                    "value": {
                        "heading_level": "h2",
                        "cards": [{"type": "item", "id": "a", "value": {"title": "About"}}],
                    },
                },
            ]
        )

        self.assertEqual(self._links(html), [("explore", "Explore")])

    def test_nothing_is_drawn_without_the_switch_the_style_or_a_heading(self):
        body = [{"type": "text", "value": "<h2>Events</h2>"}]
        cases = (
            ("switched off", body, {"hero_on_this_page": False}),
            ("another hero style", body, {"hero_style": HeroStyle.NONE}),
            ("no h2 in the body", [{"type": "text", "value": "<h3>Events</h3>"}], {}),
        )
        for what, blocks, fields in cases:
            with self.subTest(what):
                ContentPage.objects.filter(slug="community").delete()
                html = self._html(blocks, **fields)

                self.assertNotIn("app-on-this-page", html)
                self.assertNotIn('<h2 id="events"', html)
