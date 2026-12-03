"""Visual cards: an icon beside each card's title and description.

The block replaces the "explore" cards sites built in Raw HTML, so it has to
draw what they drew: an icon of at most 60 by 60 on a coloured square, in
colours a site names in hex or in its own Extra CSS.
"""

import re
from uuid import uuid4

from django.test import SimpleTestCase, TestCase
from wagtail.blocks import StructBlockValidationError
from wagtail.models import Site

from govuk.content_index.markdown import block_markdown
from govuk.models import ContentPage
from govuk.models.blocks import (
    VisualCardsBlock,
    css_colour,
    sized_icon,
    wagtail_icon_choices,
)

# The "About" icon from a site's Raw HTML cards.
ABOUT_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-64 -64 640 640" width="60" '
    'height="60" fill="#12403c" aria-hidden="true" focusable="false"><path d="M256 '
    '512a256 256 0 1 0 0-512 256 256 0 1 0 0 512z"></path></svg>'
)


def _card(**overrides) -> dict:
    value = {
        "title": "About",
        "description": "Find out what this site is.",
        "page": None,
        "external_url": "https://example.gov.uk/about/",
        "icon": "",
        "icon_svg": ABOUT_SVG,
        "icon_colour": "#12403c",
        "icon_background": "--architecture-light",
    }
    value.update(overrides)
    return {"type": "item", "value": value, "id": str(uuid4())}


def _cards(*cards, heading_level="h3") -> dict:
    return {"cards": list(cards) or [_card()], "heading_level": heading_level}


class VisualCardsRenderingTests(SimpleTestCase):
    def _render(self, *cards, **options) -> str:
        block = VisualCardsBlock()
        value = block.to_python(_cards(*cards, **options))
        return block.render(value, context={"csp_nonce": "n0nce"})

    def test_a_card_draws_the_raw_html_it_replaces(self):
        html = self._render()

        self.assertIn('<div class="section-cards visual-cards">', html)
        self.assertIn(
            '<div class="visual-card__icon visual-card__icon--background-var-architecture-light '
            'visual-card__icon--colour-12403c"><svg',
            html,
        )
        self.assertIn(
            '<h3 class="govuk-heading-m govuk-!-margin-bottom-2"><a class="govuk-link '
            'visual-card__link" href="https://example.gov.uk/about/">About</a></h3>',
            html,
        )
        self.assertIn('<p class="govuk-body">Find out what this site is.</p>', html)

    def test_the_colours_are_a_nonced_style_sheet(self):
        """The CSP blocks style attributes."""
        html = self._render(_card(), _card(title="Careers"))

        self.assertIn(
            '<style nonce="n0nce">'
            ".visual-card__icon--background-var-architecture-light"
            "{background-color:var(--architecture-light)}"
            ".visual-card__icon--colour-12403c svg{fill:#12403c}</style>",
            html,
        )
        self.assertNotIn('style="', html)

    def test_a_card_without_colours_has_no_style_sheet(self):
        html = self._render(_card(icon_colour="", icon_background=""))

        self.assertNotIn("<style", html)
        self.assertIn('<div class="visual-card__icon"><svg', html)

    def test_a_stored_colour_cannot_reach_the_style_sheet(self):
        """A page import writes stream data without running the block's validation."""
        html = self._render(
            _card(icon_colour="red}body{display:none", icon_background="var(--x);}")
        )

        self.assertNotIn("<style", html)
        self.assertNotIn("display:none", html)

    def test_a_card_without_a_link_is_a_plain_title(self):
        html = self._render(_card(external_url=""))

        self.assertNotIn("<a ", html)
        self.assertIn('govuk-!-margin-bottom-2">About</h3>', html)

    def test_a_card_without_an_icon_or_background_has_no_icon_square(self):
        html = self._render(_card(icon_svg="", icon_colour="", icon_background=""))

        self.assertNotIn("visual-card__icon", html)

    def test_titles_can_be_level_two_and_nothing_else(self):
        self.assertIn("<h2 ", self._render(heading_level="h2"))
        self.assertIn("<h3 ", self._render(heading_level="script"))

    def test_a_wagtail_icon_is_drawn_inline(self):
        """The front end has no icon sprite to point a <use> at."""
        html = self._render(_card(icon_svg="", icon="doc-full"))

        self.assertIn('viewBox="0 0 16 16"', html)
        self.assertIn('fill="currentColor" width="60" height="60"', html)
        self.assertNotIn('id="icon-doc-full"', html)
        self.assertNotIn("<use", html)
        self.assertNotIn("<!--", html)

    def test_every_registered_icon_can_be_chosen(self):
        names = [name for name, _label in wagtail_icon_choices()]

        self.assertIn("doc-full", names)
        self.assertEqual(names, sorted(names))


class VisualCardIconTests(SimpleTestCase):
    def test_an_icon_is_never_more_than_sixty_square(self):
        svg = sized_icon(
            '<svg viewBox="0 0 640 640" width="500" height="200" class="x" id="y" '
            'role="img" aria-label="Logo"><path d="M0 0h640v640H0z"/></svg>'
        )

        self.assertIn('width="60" height="60"', svg)
        self.assertIn('viewBox="0 0 640 640"', svg)
        self.assertIn('aria-hidden="true"', svg)
        for removed in ('width="500"', 'class="x"', 'id="y"', "role=", "aria-label"):
            with self.subTest(removed):
                self.assertNotIn(removed, svg)

    def test_a_drawing_with_only_a_size_scales_rather_than_crops(self):
        svg = sized_icon('<svg width="24px" height="24"><path d="M0 0h24v24H0z"/></svg>')

        self.assertIn('viewBox="0 0 24 24"', svg)

    def test_a_drawing_keeps_its_own_fill(self):
        self.assertIn('fill="#12403c"', sized_icon(ABOUT_SVG))

    def test_a_drawing_is_cleaned_like_raw_html(self):
        svg = sized_icon(
            '<svg viewBox="0 0 1 1" onload="alert(1)"><script>alert(1)</script>'
            '<use href="https://example.com/a.svg#x"/><path d="M0 0"/></svg>'
        )

        self.assertNotIn("onload", svg)
        self.assertNotIn("script", svg)
        self.assertNotIn("example.com", svg)
        self.assertIn('<path d="M0 0"></path>', svg)

    def test_markup_that_is_not_a_drawing_draws_nothing(self):
        for markup in ("<p>Hello</p>", "<svg><path/></svg><p>after</p>", ""):
            with self.subTest(markup):
                self.assertEqual(sized_icon(markup), "")


class VisualCardColourTests(SimpleTestCase):
    def test_hex_and_custom_property_colours(self):
        cases = (
            ("#12403C", "#12403c"),
            ("#fd0", "#ffdd00"),
            ("--library-light", "var(--library-light)"),
            ("var( --govuk-brand-colour )", "var(--govuk-brand-colour)"),
            ("red", ""),
            ("var(--x", ""),
            ("--x;}body{", ""),
            ("#12403c;", ""),
        )
        for value, expected in cases:
            with self.subTest(value):
                self.assertEqual(css_colour(value), expected)


class VisualCardValidationTests(SimpleTestCase):
    def _clean(self, **overrides):
        block = VisualCardsBlock()
        return block.clean(block.to_python(_cards(_card(**overrides))))

    def _error_fields(self, **overrides) -> set[str]:
        with self.assertRaises(StructBlockValidationError) as raised:
            self._clean(**overrides)
        list_error = raised.exception.block_errors["cards"]
        return set(list_error.block_errors[0].block_errors)

    def test_a_complete_card_is_accepted(self):
        self._clean()
        self._clean(icon_svg="", icon="doc-full", external_url="")

    def test_a_card_needs_a_title(self):
        self.assertEqual(self._error_fields(title=""), {"title"})

    def test_an_icon_is_a_wagtail_icon_or_a_drawing_not_both(self):
        self.assertEqual(self._error_fields(icon="doc-full"), {"icon_svg"})

    def test_pasted_markup_must_be_a_drawing(self):
        self.assertEqual(self._error_fields(icon_svg="<p>An icon</p>"), {"icon_svg"})

    def test_a_colour_must_be_hex_or_a_custom_property(self):
        self.assertEqual(
            self._error_fields(icon_colour="red", icon_background="12403c"),
            {"icon_colour", "icon_background"},
        )

    def test_saving_cleans_the_drawing(self):
        value = self._clean(icon_svg='<svg viewBox="0 0 1 1"><script>x</script><path d="M0 0"/></svg>')

        self.assertEqual(
            value["cards"][0]["icon_svg"], '<svg viewBox="0 0 1 1"><path d="M0 0"></path></svg>'
        )


class VisualCardsPageTests(TestCase):
    def setUp(self):
        self.root = Site.objects.get(is_default_site=True).root_page.specific

    def _publish(self, *cards) -> ContentPage:
        page = self.root.add_child(
            instance=ContentPage(
                title="Home",
                slug="home-page",
                body=[
                    {"type": "text", "value": "<h2>Explore more</h2>"},
                    {"type": "visual_cards", "value": _cards(*cards)},
                ],
            )
        )
        page.save_revision().publish()
        return page

    def test_the_cards_sit_in_the_text_column_with_a_nonced_style_sheet(self):
        page = self._publish(_card(page=None))

        response = self.client.get(page.url)
        html = response.content.decode()
        nonce = re.search(r'<style nonce="([^"]+)">\.visual-card', html).group(1)

        self.assertIn(f"'nonce-{nonce}'", response.headers["Content-Security-Policy"])
        self.assertNotIn("body-band", html)
        self.assertRegex(
            html, r'(?s)<div class="govuk-body rich-text-content".*Explore more.*visual-cards'
        )

    def test_a_card_can_link_to_a_page(self):
        target = self.root.add_child(instance=ContentPage(title="About", slug="about"))
        target.save_revision().publish()
        page = self._publish(_card(page=target.pk, external_url=""))

        self.assertIn(f'href="{target.url}"', self.client.get(page.url).content.decode())

    def test_a_card_links_to_a_page_or_a_url_not_both(self):
        target = self.root.add_child(instance=ContentPage(title="About", slug="about"))
        block = VisualCardsBlock()

        with self.assertRaises(StructBlockValidationError) as raised:
            block.clean(block.to_python(_cards(_card(page=target.pk))))

        card_errors = raised.exception.block_errors["cards"].block_errors[0].block_errors
        self.assertEqual(set(card_errors), {"external_url"})

    def test_the_cards_are_in_the_content_index_text(self):
        page = self._publish(_card(), _card(title="Careers", description="", external_url=""))
        child = ContentPage.objects.get(pk=page.pk).body[1]

        self.assertEqual(
            block_markdown(child.block_type, child.value),
            "- **[About](https://example.gov.uk/about/)**: Find out what this site is.\n"
            "- **Careers**",
        )
