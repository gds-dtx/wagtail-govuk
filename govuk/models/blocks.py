
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import PurePosixPath

from bs4 import BeautifulSoup
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from wagtail import blocks, hooks
from wagtail.blocks import (
    ListBlockValidationError,
    StructBlockValidationError,
    StructValue,
)
from wagtail.contrib.table_block.blocks import DEFAULT_TABLE_OPTIONS, TableBlock
from wagtail.images.blocks import ImageChooserBlock
from wagtail.snippets.blocks import SnippetChooserBlock

from .constants import (
    COMPONENT_RICH_TEXT_FEATURES,
    FRAMEWORK_WELCOME_RICH_TEXT_FEATURES,
    HEX_COLOR_VALIDATOR,
)
from .raw_html import sanitise_raw_html

# The name a row of cards is stored under in a content page's body.
CARD_ROW_BLOCK_TYPE = "cards"


class LinkStructValue(StructValue):
    @property
    def url(self):
        external_url = (self.get("external_url") or "").strip()
        if external_url:
            return external_url
        page = self.get("page")
        return (page.url or "") if page else ""


class LinkBlock(blocks.StructBlock):
    title = blocks.CharBlock(
        required=True,
        max_length=120,
    )
    page = blocks.PageChooserBlock(
        required=False,
    )
    external_url = blocks.URLBlock(
        required=False,
        help_text="Use an absolute external URL like https://www.gov.uk/help.",
    )

    class Meta:
        icon = "link"
        label = "Link"
        value_class = LinkStructValue



class InsetTextBlock(blocks.RichTextBlock):
    class Meta:
        icon = "warning"
        label = "Inset text"
        template = "blocks/framework_welcome_inset_text.html"


class WarningTextBlock(blocks.RichTextBlock):
    def __init__(self, **kwargs):
        kwargs.setdefault("features", COMPONENT_RICH_TEXT_FEATURES)
        super().__init__(**kwargs)

    class Meta:
        icon = "warning"
        label = "Warning text"
        template = "blocks/warning_text.html"


class GovukTableBlock(TableBlock):
    """A table an editor builds in a grid, rendered as a GOV.UK table.

    Wagtail's rich text has no table feature, so before this the only way to
    put one on a content page was to hand-write the HTML into a raw HTML
    embed. That is not a formatting option a content designer has.

    Cells hold text, not HTML: the renderer stays on Wagtail's default, so
    whatever is typed is escaped. A table is a place a paste from a document
    would otherwise carry markup straight onto a public page.

    The grid's menu also aligns cells and merges them. Both are stored per
    cell in the block's value (``cell`` and ``mergeCells``), which Wagtail
    keeps already; the template turns them into GOV.UK markup. The alignment
    menu offers vertical alignment too -- it is the grid's own submenu, which
    plain options cannot trim -- but only the horizontal choice is rendered.
    """

    def __init__(self, *args, table_options=None, **kwargs):
        # Wagtail hands handsontable whatever LANGUAGE_CODE is, and ours is
        # en-gb. The vendored handsontable 6.2.2 ships one locale, en-US, so
        # it logs a console error and falls back to it anyway. The strings
        # this picks are the grid's own context menu ("Insert row above"),
        # where the two spellings do not differ. Naming the locale it has
        # keeps the admin console clean.
        table_options = {
            "language": "en-US",
            "contextMenu": [
                *DEFAULT_TABLE_OPTIONS["contextMenu"],
                "---------",
                "alignment",
                "mergeCells",
            ],
            "mergeCells": True,
            **(table_options or {}),
        }
        super().__init__(*args, table_options=table_options, **kwargs)

    class Meta:
        icon = "table"
        label = "Table"
        template = "blocks/govuk_table.html"
        help_text = (
            "Right-click a cell to add or remove rows and columns, align its "
            "text, or merge it with the cells next to it. Give the table a "
            "caption: it is how somebody using a screen reader knows what the "
            "table is before reading it."
        )


# The widths a table column can be given, each a fraction of the table. Not the
# Design System's width classes: those go to the full width below the tablet
# breakpoint, which on a table's columns asks every sized one for the whole
# table. These hold at every width, and a table too wide for the screen scrolls.
TABLE_COLUMN_WIDTHS = {
    "one-quarter": ("One quarter", 1 / 4),
    "one-third": ("One third", 1 / 3),
    "one-half": ("One half", 1 / 2),
    "two-thirds": ("Two thirds", 2 / 3),
    "three-quarters": ("Three quarters", 3 / 4),
}


def _table_column_count(table_value) -> int:
    data = (table_value or {}).get("data") or []
    return len(data[0]) if data and data[0] else 0


class SizedTableBlock(blocks.StructBlock):
    """A table, with an optional width for each of its columns.

    The grid stores only what its own editor saves, so the widths sit beside it
    as a list, one per column from the left. A column without one shares out
    what the others leave.

    A table stored before the widths existed is the grid's value on its own;
    it is read as a table with no widths, and stored in this shape the next
    time its page is saved.
    """

    table = GovukTableBlock()
    column_widths = blocks.ListBlock(
        blocks.ChoiceBlock(
            choices=[
                ("auto", "Automatic"),
                *((key, label) for key, (label, _) in TABLE_COLUMN_WIDTHS.items()),
            ],
            default="auto",
            label="Width",
        ),
        default=[],
        required=False,
        label="Column widths",
        help_text=(
            "Optional. One width for each column, from the left. A column "
            "without one, or set to Automatic, shares out what is left."
        ),
    )

    class Meta:
        icon = "table"
        label = "Table"
        template = "blocks/sized_table.html"

    @staticmethod
    def _with_widths(raw):
        if isinstance(raw, dict) and "table" not in raw and "data" in raw:
            return {"table": raw, "column_widths": []}
        return raw

    def to_python(self, value):
        return super().to_python(self._with_widths(value))

    def bulk_to_python(self, values):
        return super().bulk_to_python([self._with_widths(value) for value in values])

    def clean(self, value):
        value = super().clean(value)
        widths = list(value.get("column_widths") or [])
        columns = _table_column_count(value.get("table"))
        if columns and len(widths) > columns:
            raise StructBlockValidationError(
                block_errors={
                    "column_widths": ListBlockValidationError(
                        non_block_errors=[
                            ValidationError(
                                f"The table has {columns} "
                                f"column{'s' if columns != 1 else ''}, so give "
                                f"no more than {columns} "
                                f"width{'s' if columns != 1 else ''}."
                            )
                        ]
                    )
                }
            )
        total = sum(TABLE_COLUMN_WIDTHS[width][1] for width in widths if width in TABLE_COLUMN_WIDTHS)
        if total > 1 + 1e-9:
            raise StructBlockValidationError(
                block_errors={
                    "column_widths": ListBlockValidationError(
                        non_block_errors=[
                            ValidationError(
                                "These widths add up to more than the whole table."
                            )
                        ]
                    )
                }
            )
        return value

    def get_context(self, value, parent_context=None):
        context = super().get_context(value, parent_context=parent_context)
        # A class per column.
        # A page import writes stream data without running clean, so
        # neither the width nor the number of them can be trusted.
        columns = _table_column_count(value.get("table"))
        widths = list(value.get("column_widths") or [])[:columns]
        column_classes = [
            f"app-table-col--{width}" if width in TABLE_COLUMN_WIDTHS else ""
            for width in widths
        ]
        context["column_classes"] = column_classes if any(column_classes) else []
        return context


class BodyRawHtmlBlock(blocks.RawHTMLBlock):
    """HTML written by hand, for markup the other blocks cannot make.

    The one place an editor can write HTML: rich text has no raw HTML feature.
    It is cleaned to an allowlist (``govuk.models.raw_html``) when it is saved,
    so the editor sees what will be published, and again when it is rendered,
    since an import writes stream data without running ``clean``. A fragment
    that is a table is given the scrollable region a table block has (see
    ``raw_html_block`` in ``govuk_filters``). It sits in the text column, where
    main.js gives its links and lists the GOV.UK classes.
    """

    class Meta:
        icon = "code"
        label = "Raw HTML"
        template = "blocks/raw_html.html"
        help_text = (
            "For markup the other blocks cannot make. Scripts, styles, forms, "
            "iframes and anything else that is not page content are removed "
            "when you save. Style it with classes from Settings > Customise > "
            "Extra CSS."
        )

    def clean(self, value):
        return mark_safe(sanitise_raw_html(str(super().clean(value) or "")))


class BodyTextBlock(blocks.RichTextBlock):
    """Rich text in a page body.

    No features argument, so this offers exactly what the rich text body field
    it replaced did -- the default set, which the rich text hooks extend with
    the GOV.UK button, start button, inset text and line breaks. The template runs
    it through ``page_body``, so a link to a framework CSV becomes an
    attachment.
    """

    class Meta:
        icon = "pilcrow"
        label = "Text"
        template = "blocks/text.html"


class CardBlock(blocks.StructBlock):
    """One card in a row of cards.

    The children, their names and their order are the ones section pages'
    rows had, which migration 0089 moved into content page bodies unchanged.
    """

    title = blocks.CharBlock(
        required=True,
        max_length=120,
    )
    image = ImageChooserBlock(
        required=False,
        help_text="Optional header image for this card.",
    )
    image_fit = blocks.ChoiceBlock(
        choices=[
            ("cover", "Cover"),
            ("contain", "Contain"),
        ],
        default="cover",
        required=True,
        help_text="How the header image should fit inside the card.",
    )
    text = blocks.RichTextBlock(
        required=False,
        features=["bold", "italic", "link", "ul", "ol"],
    )
    link = LinkBlock(
        required=False,
    )
    tags = blocks.ListBlock(
        SnippetChooserBlock("govuk.GovukTag", required=False),
        required=False,
        help_text="Optional tags for this card.",
    )

    class Meta:
        icon = "doc-full"
        label = "Card"


class CardRowBlock(blocks.StructBlock):
    """A row of cards under an optional heading.

    A block a content page body can hold between its text. Which cards show
    is not always the row's to say: a page with a tag filter passes the cards
    the filter left in as ``visible_cards``.
    """

    heading = blocks.CharBlock(
        required=False,
        help_text="Optional heading for this row section.",
    )
    cards = blocks.ListBlock(
        CardBlock(),
        min_num=1,
        max_num=60,
        help_text="Add between 1 and 60 cards in this row.",
    )

    # Spans the page rather than the text column where the page has no
    # sidebar. See body_layout.
    full_width = True

    class Meta:
        icon = "placeholder"
        label = "Row section"
        template = "blocks/card_row.html"

    def get_context(self, value, parent_context=None):
        context = super().get_context(value, parent_context=parent_context)
        visible_cards = context.get("visible_cards")
        context["heading"] = value.get("heading")
        context["cards"] = (
            value.get("cards") if visible_cards is None else visible_cards
        )
        return context


def _hex_colour(value) -> str:
    """``value`` as lower-case ``#rrggbb``, or "" if it is not a hex colour."""
    value = str(value or "").strip()
    try:
        HEX_COLOR_VALIDATOR(value)
    except ValidationError:
        return ""
    digits = value[1:].lower()
    if len(digits) == 3:
        digits = "".join(digit * 2 for digit in digits)
    return f"#{digits}"


def _relative_luminance(hex_colour: str) -> float:
    """WCAG 2 relative luminance of a ``#rrggbb`` colour."""
    channels = []
    for start in (1, 3, 5):
        channel = int(hex_colour[start : start + 2], 16) / 255
        channels.append(
            channel / 12.92
            if channel <= 0.04045
            else ((channel + 0.055) / 1.055) ** 2.4
        )
    red, green, blue = channels
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


class BannerStructValue(StructValue):
    @property
    def button_url(self):
        external_url = (self.get("button_external_url") or "").strip()
        if external_url:
            return external_url
        page = self.get("button_page")
        return (page.url or "") if page else ""

    @property
    def custom_colour(self):
        # Re-checked here: a page import skips ``clean`` and this goes into CSS.
        if str(self.get("style") or "").lower() != "custom":
            return ""
        return _hex_colour(self.get("colour"))

    @property
    def custom_class(self):
        # Keyed on the colour so banners of the same colour share a rule.
        if not self.custom_colour:
            return ""
        return f"body-banner--colour-{self.custom_colour[1:]}"

    @property
    def custom_style_sheet(self):
        # The inverse button's text takes the background colour instead of the
        # brand colour, except when focused, which GOV.UK Frontend makes yellow.
        background = self.custom_colour
        if not background:
            return ""
        banner = f".{self.custom_class}"
        rules = [f"{banner}{{background-color:{background}}}"]
        if self.is_dark:
            selectors = ",".join(
                f"{banner} .govuk-button--inverse{state}"
                for state in (":not(:focus)", ":hover", ":active")
            )
            rules.append(f"{selectors}{{color:{background}}}")
        return "".join(rules)

    @property
    def scheme(self):
        # Never the stored value, which an import could have set to anything.
        if self.custom_colour:
            return "custom"
        if str(self.get("style") or "").lower() == "light":
            return "light"
        return "brand"

    @property
    def is_dark(self):
        """Whether the background wants white text and an inverse button."""
        scheme = self.scheme
        if scheme != "custom":
            return scheme == "brand"
        luminance = _relative_luminance(self.custom_colour)
        return (1.05 / (luminance + 0.05)) >= ((luminance + 0.05) / 0.05)


class BannerBlock(blocks.StructBlock):
    """A coloured band with a heading, text, HTML and a button.

    The button's text and destination are separate fields rather than a
    LinkBlock, whose title is always required; ``clean`` asks for both or neither.
    """

    heading = blocks.CharBlock(
        required=False,
        max_length=120,
    )
    text = blocks.RichTextBlock(
        required=False,
        features=["bold", "italic", "link"],
    )
    raw_html = BodyRawHtmlBlock(
        required=False,
        label="Raw HTML",
        help_text=(
            "Optional. Scripts, styles, forms and iframes are removed on save. "
            "Style it with classes from Settings > Customise > Extra CSS."
        ),
    )
    button_text = blocks.CharBlock(
        required=False,
        max_length=60,
        help_text="Optional. Leave blank for a banner without a button.",
    )
    button_page = blocks.PageChooserBlock(
        required=False,
    )
    button_external_url = blocks.URLBlock(
        required=False,
        help_text="Use an absolute external URL like https://www.gov.uk/help.",
    )
    style = blocks.ChoiceBlock(
        choices=[
            ("brand", "Brand colour"),
            ("light", "Light"),
            ("custom", "Custom colour"),
        ],
        default="brand",
        required=True,
    )
    colour = blocks.CharBlock(
        required=False,
        max_length=7,
        validators=[HEX_COLOR_VALIDATOR],
        help_text="For a custom colour: a hex colour such as #ca357c.",
    )

    # See CardRowBlock.full_width.
    full_width = True

    class Meta:
        icon = "pick"
        label = "Banner"
        template = "blocks/banner.html"
        value_class = BannerStructValue

    def clean(self, value):
        value = super().clean(value)
        if not (
            (value.get("heading") or "").strip()
            or (value.get("text") and value.get("text").source.strip())
            or str(value.get("raw_html") or "").strip()
        ):
            raise StructBlockValidationError(
                block_errors={
                    "heading": ValidationError(
                        "Give the banner a heading, some text or some HTML."
                    )
                }
            )
        if value.get("style") == "custom" and not (value.get("colour") or "").strip():
            raise StructBlockValidationError(
                block_errors={
                    "colour": ValidationError(
                        "Enter a colour, or choose the brand or light style."
                    )
                }
            )
        has_text = bool((value.get("button_text") or "").strip())
        has_destination = bool(
            value.get("button_page") or (value.get("button_external_url") or "").strip()
        )
        if has_text and not has_destination:
            raise StructBlockValidationError(
                block_errors={
                    "button_page": ValidationError(
                        "Choose a page or enter a URL for the button."
                    )
                }
            )
        if has_destination and not has_text:
            raise StructBlockValidationError(
                block_errors={
                    "button_text": ValidationError(
                        "Give the button some text, or remove where it goes."
                    )
                }
            )
        return value


_CSS_PROPERTY_RE = re.compile(r"--([A-Za-z0-9_-]+)|var\(\s*--([A-Za-z0-9_-]+)\s*\)")


def css_colour(value) -> str:
    """``value`` as ``#rrggbb`` or ``var(--name)``, or "" if it is neither.

    Checked again at render time: an import skips ``clean`` and this goes into CSS.
    """
    hex_colour = _hex_colour(value)
    if hex_colour:
        return hex_colour
    match = _CSS_PROPERTY_RE.fullmatch(str(value or "").strip())
    if not match:
        return ""
    return f"var(--{match.group(1) or match.group(2)})"


def validate_css_colour(value):
    if (value or "").strip() and not css_colour(value):
        raise ValidationError(
            "Enter a hex colour such as #12403c, or a CSS custom property such as "
            "--library-light."
        )


def colour_class(base: str, kind: str, colour: str) -> str:
    """A class for ``colour`` (from ``css_colour``), keyed on it so uses of one colour share a rule."""
    if colour.startswith("#"):
        return f"{base}--{kind}-{colour[1:]}"
    return f"{base}--{kind}-var{colour[len('var(-'):-1]}"


@lru_cache(maxsize=1)
def _wagtail_icons() -> dict[str, str]:
    """Every icon registered with Wagtail, name to template."""
    templates = []
    for register in hooks.get_hooks("register_icons"):
        templates = register(templates)
    return {PurePosixPath(template).stem: template for template in templates}


def wagtail_icon_choices():
    return [
        (name, name.replace("-", " ").capitalize()) for name in sorted(_wagtail_icons())
    ]


@lru_cache(maxsize=None)
def wagtail_icon_markup(name: str) -> str:
    template = _wagtail_icons().get(name)
    return render_to_string(template) if template else ""


_SVG_OPEN_RE = re.compile(r'<svg\b((?:[^>"]|"[^"]*")*)>')
# nh3 writes every attribute double-quoted and escaped.
_ATTRIBUTE_RE = re.compile(r'([^\s="]+)="([^"]*)"')
# Set here rather than kept: the size, and what makes it a decoration.
_REPLACED_SVG_ATTRIBUTES = {
    "class", "focusable", "height", "id", "role", "tabindex", "title", "width",
    "x", "y",
}
ICON_SIZE = 60


def cleaned_svg(markup: str) -> str:
    """``markup`` cleaned to the Raw HTML allowlist, or "" if it is not one drawing."""
    cleaned = sanitise_raw_html(markup or "").strip()
    if not (cleaned.startswith("<svg") and cleaned.endswith("</svg>")):
        return ""
    return cleaned


def sized_icon(markup: str, size: int = ICON_SIZE) -> str:
    """A drawing at no more than ``size`` square, hidden from screen readers.

    A drawing with a size but no viewBox is given one, so it scales rather than
    being cropped. One without a fill takes the text colour.
    """
    cleaned = cleaned_svg(markup)
    opening = _SVG_OPEN_RE.match(cleaned)
    if not opening:
        return ""
    attributes = dict(_ATTRIBUTE_RE.findall(opening.group(1)))
    if "viewBox" not in attributes:
        width, height = (
            re.sub(r"px$", "", attributes.get(name, "").strip())
            for name in ("width", "height")
        )
        try:
            if float(width) > 0 and float(height) > 0:
                attributes["viewBox"] = f"0 0 {width} {height}"
        except ValueError:
            pass
    kept = {
        name: value
        for name, value in attributes.items()
        if name not in _REPLACED_SVG_ATTRIBUTES and not name.startswith("aria-")
    }
    kept.setdefault("xmlns", "http://www.w3.org/2000/svg")
    kept.setdefault("fill", "currentColor")
    kept.update(
        width=str(size),
        height=str(size),
        focusable="false",
    )
    kept["aria-hidden"] = "true"
    opening_tag = "<svg " + " ".join(f'{name}="{value}"' for name, value in kept.items()) + ">"
    return mark_safe(opening_tag + cleaned[opening.end() :])


_CARD_ICON = "visual-card__icon"


class VisualCardStructValue(StructValue):
    @property
    def url(self):
        external_url = (self.get("external_url") or "").strip()
        if external_url:
            return external_url
        page = self.get("page")
        return (page.url or "") if page else ""

    @property
    def icon_markup(self):
        svg = (self.get("icon_svg") or "").strip()
        if svg:
            return sized_icon(svg)
        name = self.get("icon") or ""
        return sized_icon(wagtail_icon_markup(name)) if name else ""

    @property
    def colour(self):
        return css_colour(self.get("icon_colour"))

    @property
    def background(self):
        return css_colour(self.get("icon_background"))

    @property
    def icon_classes(self):
        classes = []
        if self.background:
            classes.append(colour_class(_CARD_ICON, "background", self.background))
        if self.colour:
            classes.append(colour_class(_CARD_ICON, "colour", self.colour))
        return " ".join(classes)

    @property
    def style_rules(self):
        rules = []
        if self.background:
            rules.append(
                f".{colour_class(_CARD_ICON, 'background', self.background)}"
                f"{{background-color:{self.background}}}"
            )
        if self.colour:
            rules.append(f".{colour_class(_CARD_ICON, 'colour', self.colour)} svg{{fill:{self.colour}}}")
        return rules


class VisualCardBlock(blocks.StructBlock):
    title = blocks.CharBlock(required=True, max_length=120)
    description = blocks.TextBlock(required=False, rows=2)
    page = blocks.PageChooserBlock(required=False, label="Link to a page")
    external_url = blocks.URLBlock(
        required=False,
        label="Or link to a URL",
        help_text="Leave both blank for a card that is not a link.",
    )
    icon = blocks.ChoiceBlock(
        choices=wagtail_icon_choices,
        required=False,
        search_index=False,
        help_text="One of Wagtail's icons, or paste your own SVG below.",
    )
    icon_svg = blocks.TextBlock(
        required=False,
        search_index=False,
        label="Icon SVG",
        help_text=(
            "Paste the SVG code for a drawing, shown at up to 60 by 60 pixels. Scripts, styles "
            "and links to other files are removed when you save."
        ),
    )
    icon_colour = blocks.CharBlock(
        required=False,
        max_length=80,
        search_index=False,
        validators=[validate_css_colour],
        help_text=(
            "A hex colour such as #12403c, or a custom property from Settings > "
            "Customise > Extra CSS such as --library-dark. Parts of the drawing "
            "with a fill of their own keep it."
        ),
    )
    icon_background = blocks.CharBlock(
        required=False,
        max_length=80,
        search_index=False,
        validators=[validate_css_colour],
        label="Icon background colour",
        help_text="The square behind the icon, as for the icon colour.",
    )

    class Meta:
        icon = "image"
        label = "Card"
        value_class = VisualCardStructValue

    def clean(self, value):
        value = super().clean(value)
        if value.get("page") and (value.get("external_url") or "").strip():
            raise StructBlockValidationError(
                block_errors={
                    "external_url": ValidationError("Link to a page or a URL, not both.")
                }
            )
        svg = (value.get("icon_svg") or "").strip()
        if svg:
            if value.get("icon"):
                raise StructBlockValidationError(
                    block_errors={
                        "icon_svg": ValidationError(
                            "Choose a Wagtail icon or paste an SVG, not both."
                        )
                    }
                )
            cleaned = cleaned_svg(svg)
            if not cleaned:
                raise StructBlockValidationError(
                    block_errors={
                        "icon_svg": ValidationError(
                            "Paste the code for one SVG drawing, from its opening svg tag to its closing one."
                        )
                    }
                )
            value["icon_svg"] = cleaned
        return value


class VisualCardsStructValue(StructValue):
    @property
    def heading_tag(self):
        # Never the stored value, which an import could have set to anything.
        return "h2" if self.get("heading_level") == "h2" else "h3"

    @property
    def style_sheet(self):
        rules = []
        for card in self.get("cards") or []:
            rules.extend(rule for rule in card.style_rules if rule not in rules)
        return "".join(rules)


class VisualCardsBlock(blocks.StructBlock):
    """Cards with an icon beside the title and description, up to two to a row.

    Kept in the text column, like raw HTML, rather than a band across the page.
    """

    cards = blocks.ListBlock(VisualCardBlock(), min_num=1, max_num=20)
    heading_level = blocks.ChoiceBlock(
        choices=[("h3", "Level 3"), ("h2", "Level 2")],
        default="h3",
        required=True,
        search_index=False,
        label="Card title heading level",
        help_text="Level 3 under a heading in the text above; level 2 if there is none.",
    )

    class Meta:
        icon = "image"
        label = "Visual cards"
        template = "blocks/visual_cards.html"
        value_class = VisualCardsStructValue


class ContentBodyBlock(blocks.StreamBlock):
    """Prose, tables, cards and banners, in whatever order the page needs them.

    The whole of a content page's body. The block type names are stored with
    each block, so renaming one means migrating every page that uses it.
    """

    text = BodyTextBlock()
    table = SizedTableBlock()
    cards = CardRowBlock(label="Cards")
    visual_cards = VisualCardsBlock()
    banner = BannerBlock()
    inset_text = InsetTextBlock(features=FRAMEWORK_WELCOME_RICH_TEXT_FEATURES)
    warning_text = WarningTextBlock()
    raw_html = BodyRawHtmlBlock()

    class Meta:
        required = False
        template = "blocks/content_body.html"


@dataclass
class BodySegment:
    """A stretch of a page body laid out the same way.

    Either one full-width block, or a run of blocks that share the text column.
    Each item is ``{"block": <stream child>, "cards": <visible cards or None>,
    "first_cards": bool}``.
    """

    full_width: bool
    items: list[dict] = field(default_factory=list)


@dataclass
class BodyLayout:
    segments: list[BodySegment]
    # The level 2 headings, {"text", "id"}, when the page lists them.
    headings: list[dict] = field(default_factory=list)

    @property
    def full_width(self) -> bool:
        return any(segment.full_width for segment in self.segments)


def body_layout(
    stream, *, allow_full_width: bool, visible_cards=None, heading_ids: bool = False
) -> BodyLayout:
    """Group a body stream into the segments its template lays out.

    A card row or banner spans the page only where ``allow_full_width`` says
    the page has no sidebar beside its text; next to one there is no room to
    break out, and every block stays in the column.

    ``visible_cards`` is the tag filter's answer, keyed by the row's position in
    the stream (see ``govuk.models.cards``). A row it leaves without a card is
    not laid out at all, heading and all. ``first_cards`` marks the
    first row that is, where the filter control goes.

    With ``heading_ids`` each item also carries the ids its h2s are given, and
    the layout the headings, for the "On this page" links.
    """
    segments: list[BodySegment] = []
    seen_cards = False
    for index, child in enumerate(stream or []):
        is_card_row = child.block_type == CARD_ROW_BLOCK_TYPE
        cards = None
        if is_card_row and visible_cards is not None:
            cards = visible_cards.get(index, [])
            if not cards:
                continue
        item = {
            "block": child,
            "cards": cards,
            "first_cards": is_card_row and not seen_cards,
        }
        seen_cards = seen_cards or is_card_row

        if allow_full_width and getattr(child.block, "full_width", False):
            segments.append(BodySegment(full_width=True, items=[item]))
        elif segments and not segments[-1].full_width:
            segments[-1].items.append(item)
        else:
            segments.append(BodySegment(full_width=False, items=[item]))
    layout = BodyLayout(segments=segments)
    if heading_ids:
        layout.headings = _give_headings_ids(
            [item for segment in segments for item in segment.items]
        )
    return layout


# Ids the page around a body uses already.
_PAGE_IDS = frozenset(
    {
        "back-to-top", "body-tag-filter", "contents", "main-content", "navigation",
        "page-feedback", "update-history",
    }
)


def _block_h2s(child) -> tuple[list[tuple[str, str]], set[str]]:
    """Each h2 a block draws, as (text, id it has), and every id in its HTML."""
    if child.block_type in (CARD_ROW_BLOCK_TYPE, "banner"):
        heading = (child.value.get("heading") or "").strip()
        return ([(heading, "")] if heading else []), set()
    if child.block_type == "text":
        html = child.value.source
    elif child.block_type == "raw_html":
        # As raw_html_block will draw it.
        html = sanitise_raw_html(str(child.value or ""))
    else:
        return [], set()
    soup = BeautifulSoup(html, "html.parser")
    h2s = [(h2.get_text(" ", strip=True), h2.get("id") or "") for h2 in soup.find_all("h2")]
    return h2s, {tag["id"] for tag in soup.find_all(id=True)}


def _give_headings_ids(items) -> list[dict]:
    """Ids for every h2 the items draw, on ``item["heading_ids"]``; the headings listed.

    An id written in Raw HTML is kept, and no new id takes one already on the page.
    """
    found = [_block_h2s(item["block"]) for item in items]
    taken = set(_PAGE_IDS).union(*(ids for _h2s, ids in found))
    headings = []
    for item, (h2s, _ids) in zip(items, found):
        new_ids = []
        for text, anchor in h2s:
            new_id = ""
            if not anchor and text:
                base = slugify(text) or "section"
                new_id, number = base, 2
                while new_id in taken:
                    new_id, number = f"{base}-{number}", number + 1
                taken.add(new_id)
            new_ids.append(new_id)
            if text:
                headings.append({"text": text, "id": anchor or new_id})
        item["heading_ids"] = new_ids
    return headings

