
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.functions import Coalesce
from django.utils.safestring import mark_safe
from modelcluster.contrib.taggit import ClusterTaggableManager
from wagtail.admin.panels import FieldPanel, InlinePanel
from wagtail.fields import RichTextField, StreamField
from wagtail.models import Page, Site

from govuk.features import catalogue_enabled
from govuk.utils import row_id_from_text

from .blocks import (
    ContentBodyBlock,
    cleaned_svg,
    colour_class,
    css_colour,
    sized_icon,
    validate_css_colour,
    wagtail_icon_choices,
    wagtail_icon_markup,
)
from .cards import filter_cards
from .constants import THIS_SITE_SOURCE_FILTER
from .content_discovery import ExternalContentItem
from .panels import (
    base_content_panels,
    content_settings_panels,
    hero_style_panels,
    page_settings_panels,
)
from .raw_html import sanitise_raw_html
from .tags import (
    ContentPageTag,
    ExternalContentItemTag,
    FrameworkContentPageTag,
    FrameworkMainPageTag,
    GovukTag,
)


class HeroStyle(models.TextChoices):
    """The five mutually-exclusive ways a page can present its hero."""

    HIDDEN = "hidden", "Not visible"
    NONE = "none", "No styling"
    LARGE_TEXT = "large_text", "Large text"
    STYLED = "styled", "Hero styling"
    COMBINED = "combined", "Combined service navigation and hero styling"


HERO_ICON_SIZE = 80
_MASTHEAD = "masthead"
_CLASS_NAME_RE = re.compile(r"-?[_A-Za-z][_A-Za-z0-9-]*")


class HeroStyleMixin(models.Model):
    """A single ``hero_style`` choice in place of the old on/off hero toggles.

    Replaces the ``enable_hero_styling`` and
    ``enable_combined_service_navigation_and_hero_styling`` booleans, whose two
    checkboxes described mutually-exclusive modes. The properties are read by
    ``base.html``; Django templates return empty for a missing attribute, so a
    page without this mixin falls through to the plain-hero branch unchanged.
    """

    hero_style = models.CharField(
        max_length=20,
        choices=HeroStyle.choices,
        default=HeroStyle.NONE,
        verbose_name="Hero style",
        help_text="How the hero (page title and intro) is shown at the top of the page.",
    )
    # The rest are read only by "Hero styling". Blank, it is the plain band.
    hero_background_colour = models.CharField(
        max_length=80,
        blank=True,
        validators=[validate_css_colour],
        verbose_name="Background colour",
        help_text=(
            "A hex colour such as #c0e3e0, or a custom property from Settings > "
            "Customise > Extra CSS such as --architecture-light. Blank for the "
            "site's secondary colour."
        ),
    )
    hero_text_colour = models.CharField(
        max_length=80,
        blank=True,
        validators=[validate_css_colour],
        verbose_name="Text colour",
        help_text="For the title, intro, HTML and icon, as for the background. Links keep theirs.",
    )
    hero_icon = models.CharField(
        max_length=100,
        blank=True,
        choices=wagtail_icon_choices,
        verbose_name="Icon",
        help_text=(
            "Shown to the right of the text, not on phones. One of Wagtail's "
            "icons, or paste your own SVG below."
        ),
    )
    hero_icon_svg = models.TextField(
        blank=True,
        verbose_name="Icon SVG",
        help_text=(
            "Paste the SVG code for a drawing, shown at up to 80 by 80 pixels. "
            "Scripts, styles and links to other files are removed when you save."
        ),
    )
    hero_html = models.TextField(
        blank=True,
        verbose_name="HTML",
        help_text=(
            "Shown below the intro, for markup the hero has no field for. Cleaned "
            "as a Raw HTML block is."
        ),
    )
    hero_css_classes = models.CharField(
        max_length=255,
        blank=True,
        validators=[
            RegexValidator(
                r"^\s*(-?[_A-Za-z][_A-Za-z0-9-]*\s*)*$",
                "Enter class names separated by spaces.",
            )
        ],
        verbose_name="CSS classes",
        help_text="Classes from Settings > Customise > Extra CSS for the band, separated by spaces.",
    )
    hero_on_this_page = models.BooleanField(
        default=False,
        verbose_name="Show “On this page”",
        help_text="Below the hero, links to the page's level 2 headings.",
    )

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        svg = (self.hero_icon_svg or "").strip()
        if svg:
            if self.hero_icon:
                raise ValidationError(
                    {"hero_icon_svg": "Choose a Wagtail icon or paste an SVG, not both."}
                )
            cleaned = cleaned_svg(svg)
            if not cleaned:
                raise ValidationError(
                    {
                        "hero_icon_svg": (
                            "Paste the code for one SVG drawing, from its opening "
                            "svg tag to its closing one."
                        )
                    }
                )
            self.hero_icon_svg = cleaned
        self.hero_html = sanitise_raw_html(self.hero_html or "").strip()

    # What the styled hero draws, checked again here: an import skips ``clean``.

    @property
    def hero_band_classes(self) -> str:
        classes = [
            name
            for name in (self.hero_css_classes or "").split()
            if _CLASS_NAME_RE.fullmatch(name)
        ]
        background = css_colour(self.hero_background_colour)
        text = css_colour(self.hero_text_colour)
        if background:
            classes.append(colour_class(_MASTHEAD, "background", background))
        if text:
            classes.append(colour_class(_MASTHEAD, "text", text))
        return " ".join(classes)

    @property
    def hero_style_sheet(self) -> str:
        rules = []
        background = css_colour(self.hero_background_colour)
        text = css_colour(self.hero_text_colour)
        if background:
            rules.append(
                f".{colour_class(_MASTHEAD, 'background', background)}"
                f"{{background-color:{background}}}"
            )
        if text:
            band = f".{colour_class(_MASTHEAD, 'text', text)}"
            # The Design System colours its text classes itself.
            rules.append(f"{band},{band} .masthead__row :not(a,a *){{color:{text}}}")
        return "".join(rules)

    @property
    def hero_icon_markup(self) -> str:
        svg = (self.hero_icon_svg or "").strip()
        if svg:
            return sized_icon(svg, size=HERO_ICON_SIZE)
        if self.hero_icon:
            return sized_icon(wagtail_icon_markup(self.hero_icon), size=HERO_ICON_SIZE)
        return ""

    @property
    def hero_html_markup(self) -> str:
        return mark_safe(sanitise_raw_html(self.hero_html or "").strip())

    @property
    def hero_is_large_text(self) -> bool:
        return self.hero_style == HeroStyle.LARGE_TEXT

    @property
    def hero_is_styled(self) -> bool:
        return self.hero_style == HeroStyle.STYLED

    @property
    def hero_is_combined(self) -> bool:
        return self.hero_style == HeroStyle.COMBINED

    @property
    def hero_uses_masthead(self) -> bool:
        return self.hero_style in {HeroStyle.STYLED, HeroStyle.COMBINED}

    @property
    def shows_on_this_page(self) -> bool:
        return self.hero_is_styled and self.hero_on_this_page


class BreadcrumbMixin(models.Model):
    """Per-page switch for the breadcrumb trail on the non-framework page types.

    The trail itself is still assembled by the context processor; this only
    decides whether it renders. On a combined service-navigation/hero page it
    renders above the hero on the dark background (govuk-breadcrumbs--inverse);
    everywhere else it renders in its usual place between header and main. The
    framework page types keep their own fixed breadcrumb rules and do not use
    this.
    """

    show_breadcrumbs = models.BooleanField(
        default=True,
        verbose_name="Show breadcrumbs",
        help_text="Show the breadcrumb trail at the top of the page.",
    )

    class Meta:
        abstract = True


class BaseContentPage(Page):
    """Shared hero, body and settings fields for the content-style page types.

    ``ContentPage`` and the two framework page types (``FrameworkMainPage`` and
    ``FrameworkContentPage``) all carry the same hero/body/settings fields.
    Holding them on an abstract base keeps the three concrete types from each
    writing the same twelve fields out. Being abstract, the base contributes its
    columns to each subclass's own table, so every page type keeps its own
    concrete columns -- exactly what Wagtail's multi-table inheritance needs.

    Hero *presentation* (``hero_style``) is not here: plain ``ContentPage`` adds
    ``HeroStyleMixin`` for it, while the framework page types render their hero
    in-column and never expose it, so they stay without the field.
    """

    hero_title = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional hero heading. If blank, the page title is used.",
    )
    hero_intro = RichTextField(
        blank=True,
        features=["bold", "italic", "link"],
    )
    author = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Optional author name displayed above the main content.",
    )
    show_last_updated_date = models.BooleanField(
        default=False,
        verbose_name="Show last updated date",
        help_text="Show the page last updated date above the main content.",
    )
    show_page_content_metadata = models.BooleanField(
        default=False,
        verbose_name="Show page content metadata",
        help_text="Show page metadata above the main content.",
    )
    # One stream for the whole body. It was a rich text field with a stream
    # of further blocks after it until migrations 0087-0088 moved each page's
    # rich text into a Text block at the head of the stream.
    body = StreamField(
        ContentBodyBlock(),
        blank=True,
        use_json_field=True,
        verbose_name="Content blocks",
        help_text=(
            "Build the page from blocks - text, tables, cards, banners and "
            "inset text - in the order you want them to appear."
        ),
    )
    enable_free_text_heading_navigation = models.BooleanField(
        default=False,
        verbose_name="Enable sidebar heading navigation",
        help_text="Show free text in a two-thirds and one-third layout with an automatic clickable heading list.",
    )

    class Meta:
        abstract = True




class CardTagOptionsMixin(models.Model):
    """The card tag switches for a page whose body holds card rows.

    Both apply across every row on the page: the filter is one control that
    narrows all of them, and the display puts each card's tags on it.
    """

    enable_tag_filter = models.BooleanField(
        default=False,
        verbose_name="Enable tag filter",
        help_text="Show a tag filter control above the cards.",
    )
    enable_tag_display = models.BooleanField(
        default=False,
        verbose_name="Enable tag display",
        help_text="Show tag labels on cards.",
    )

    class Meta:
        abstract = True


class ContentBodyContextMixin:
    """Body context for ``content_page.html``, shared with ``ContentMainPage``."""

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)
        # Plain content pages carry no role navigation, so the sidebar heading
        # navigation is offered whenever it is switched on.
        context["heading_navigation"] = self.enable_free_text_heading_navigation
        card_filter = filter_cards(
            self.body, request, enabled=self.enable_tag_filter
        )
        context["card_filter"] = card_filter
        context["available_tags"] = card_filter.available_tags
        context["selected_tag"] = card_filter.selected_tag
        return context


class ContentPage(
    ContentBodyContextMixin, HeroStyleMixin, BreadcrumbMixin, CardTagOptionsMixin, BaseContentPage
):
    parent_page_types = [
        "govuk.ContentPage",
        "govuk.FrameworkMainPage",
        "govuk.FrameworkContentPage",
        "govuk.TagListingsPage",
        "govuk.FrameworkSkillsPage",
        "govuk.ContentMainPage",
    ]
    subpage_types = [
        "govuk.ContentPage",
        "govuk.FrameworkMainPage",
        "govuk.TagListingsPage",
        "govuk.FrameworkSkillsPage",
        "govuk.ContentMainPage",
    ]
    tags = ClusterTaggableManager(through="govuk.ContentPageTag", blank=True)

    content_panels = base_content_panels()

    settings_panels = content_settings_panels()




class TagListingsPage(HeroStyleMixin, BreadcrumbMixin, Page):
    class SortOrder(models.TextChoices):
        NEWEST_FIRST = "newest_first", "Newest first"
        ALPHABETICAL = "alphabetical_az", "Alphabetical (A-Z)"

    hero_title = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional hero heading. If blank, the page title is used.",
    )
    hero_intro = RichTextField(
        blank=True,
        features=["bold", "italic", "link"],
    )
    author = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Optional author name displayed above the main content.",
    )
    show_last_updated_date = models.BooleanField(
        default=False,
        verbose_name="Show last updated date",
        help_text="Show the page last updated date above the main content.",
    )
    show_page_content_metadata = models.BooleanField(
        default=False,
        verbose_name="Show page content metadata",
        help_text="Show page metadata above the main content.",
    )
    free_text = RichTextField(blank=True)
    enable_free_text_heading_navigation = models.BooleanField(
        default=False,
        verbose_name="Enable sidebar heading navigation",
        help_text="Show free text in a two-thirds and one-third layout with an automatic clickable heading list.",
    )
    enable_tag_filter = models.BooleanField(
        default=False,
        verbose_name="Enable tag filter",
        help_text="Show a tag filter control above the listings.",
    )
    enable_source_filter = models.BooleanField(
        default=False,
        verbose_name="Enable source filter",
        help_text="Show a source filter control above the listings.",
    )
    enable_source_display = models.BooleanField(
        default=False,
        verbose_name="Enable source display",
        help_text="Show source labels on listing cards.",
    )
    enable_tag_display = models.BooleanField(
        default=False,
        verbose_name="Enable tag display",
        help_text="Show tag labels on listing cards.",
    )
    show_private_cards_to_non_authenticated_users = models.BooleanField(
        default=False,
        verbose_name="Show private cards to non-authenticated users",
        help_text=(
            "Show cards for private pages to users who are not signed in. "
            "Opening those pages still requires signing in."
        ),
    )
    hide_last_updated = models.BooleanField(
        default=False,
        verbose_name="Hide last updated",
        help_text="Hide the last updated date below each listing.",
    )
    sort_order = models.CharField(
        max_length=20,
        choices=SortOrder.choices,
        default=SortOrder.NEWEST_FIRST,
        verbose_name="Sort order",
        help_text="Choose how listing cards are ordered.",
    )
    tags = ClusterTaggableManager(
        through="govuk.TagListingsPageTag",
        blank=True,
    )

    parent_page_types = [
        "govuk.ContentPage",
        "govuk.TagListingsPage",
        "govuk.FrameworkSkillsPage",
        "govuk.FrameworkMainPage",
        "govuk.FrameworkContentPage",
        "govuk.ContentMainPage",
    ]
    subpage_types = [
        "govuk.ContentPage",
        "govuk.FrameworkMainPage",
        "govuk.TagListingsPage",
        "govuk.FrameworkSkillsPage",
        "govuk.ContentMainPage",
    ]

    content_panels = Page.content_panels + [
        FieldPanel("hero_title"),
        FieldPanel("hero_intro"),
        FieldPanel("author"),
        InlinePanel("tagged_items", heading="Tags to list", label="Tag", min_num=1),
        FieldPanel("free_text"),
    ]

    settings_panels = page_settings_panels() + hero_style_panels() + [
        FieldPanel("show_breadcrumbs"),
        FieldPanel("show_last_updated_date"),
        FieldPanel("show_page_content_metadata"),
        FieldPanel("enable_source_filter"),
        FieldPanel("enable_source_display"),
        FieldPanel("enable_tag_filter"),
        FieldPanel("enable_tag_display"),
        FieldPanel("show_private_cards_to_non_authenticated_users"),
        FieldPanel("hide_last_updated"),
        FieldPanel("sort_order"),
        FieldPanel("enable_free_text_heading_navigation"),
    ]

    def _configured_tag_ids(self) -> list[int]:
        return list(self.tags.values_list("id", flat=True))

    def _this_site_source_labels(self, *, request=None) -> tuple[str, str]:
        site_name = ""
        if request is not None:
            site = Site.find_for_request(request)
            if isinstance(site, Site):
                site_name = (site.site_name or "").strip()

        display_label = site_name or "This site"
        filter_label = f"{site_name} (this site)" if site_name else "This site"
        return display_label, filter_label

    def _external_listing_queryset(self, *, tag_ids: list[int], request=None):
        if not tag_ids:
            return ExternalContentItem.objects.none()
        queryset = ExternalContentItem.objects.filter(
            hidden=False, tags__id__in=tag_ids
        )
        if request is None or not request.user.is_authenticated:
            queryset = queryset.filter(private=False)
        return queryset.distinct().select_related("source").prefetch_related("tags")

    def _page_listing_querysets(self, *, tag_ids: list[int], request=None):
        if not tag_ids:
            return []

        page_sort_updated = Coalesce(
            "last_published_at",
            "latest_revision_created_at",
            "first_published_at",
        )
        page_querysets = [
            ContentPage.objects.live()
            .filter(tags__id__in=tag_ids)
            .annotate(sort_updated=page_sort_updated)
            .prefetch_related("tags", "view_restrictions")
            .distinct(),
        ]
        # A tag listing is a platform page type and the framework's content
        # pages are not, so they are listed only where they can be read. See
        # ``without_framework_pages``; this one is a whole queryset rather than
        # a filter on a shared one, so there is no query to run at all. Roles
        # are snippets now rather than pages, so they no longer appear here.
        from .framework.pages import FrameworkContentPage, FrameworkMainPage

        if settings.FEATURE_FLAGS.get("SKILLS"):
            page_querysets += [
                FrameworkMainPage.objects.live()
                .filter(tags__id__in=tag_ids)
                .annotate(sort_updated=page_sort_updated)
                .prefetch_related("tags", "view_restrictions")
                .distinct(),
                FrameworkContentPage.objects.live()
                .filter(tags__id__in=tag_ids)
                .annotate(sort_updated=page_sort_updated)
                .prefetch_related("tags", "view_restrictions")
                .distinct(),
            ]
        if catalogue_enabled():
            from .catalogue import ContentMainPage

            page_querysets.append(
                ContentMainPage.objects.live()
                .filter(tags__id__in=tag_ids)
                .annotate(sort_updated=page_sort_updated)
                .prefetch_related("tags", "view_restrictions")
                .distinct()
            )
        is_authenticated = bool(request and request.user.is_authenticated)
        if (
            not is_authenticated
            and not self.show_private_cards_to_non_authenticated_users
        ):
            page_querysets = [queryset.public() for queryset in page_querysets]
        return page_querysets

    def _page_listing_items(
        self,
        *,
        tag_ids: list[int],
        selected_tag_id: int | None = None,
        request=None,
        this_site_source_label: str = "",
    ) -> list[dict]:
        page_querysets = self._page_listing_querysets(tag_ids=tag_ids, request=request)
        if not page_querysets:
            return []

        page_items: list[dict] = []
        for queryset in page_querysets:
            if selected_tag_id is not None:
                queryset = queryset.filter(tags__id=selected_tag_id)
            for page in queryset:
                page_items.append(
                    {
                        "id": page.id,
                        "url": page.url or page.url_path,
                        "title": page.hero_title or page.title,
                        "summary": page.hero_intro or page.search_description or "",
                        "source": (
                            {"name": this_site_source_label}
                            if this_site_source_label
                            else None
                        ),
                        "tags": [tag.name for tag in page.tags.all()],
                        "private": bool(page.view_restrictions.all()),
                        "metadata": {},
                        "updated_at": page.last_published_at or page.sort_updated,
                        "created_at": page.first_published_at,
                        "published_at": page.first_published_at,
                        "last_seen_at": page.last_published_at,
                        "sort_updated": page.sort_updated,
                    }
                )
        return page_items

    def _available_filter_tags(
        self, *, tag_ids: list[int], request=None
    ) -> list["GovukTag"]:
        if not tag_ids:
            return []

        available_tag_ids: set[int] = set(tag_ids)

        external_item_ids = list(
            self._external_listing_queryset(
                tag_ids=tag_ids, request=request
            ).values_list("id", flat=True)
        )
        if external_item_ids:
            available_tag_ids.update(
                ExternalContentItemTag.objects.filter(
                    content_object_id__in=external_item_ids
                ).values_list("tag_id", flat=True)
            )

        # Keyed by model rather than indexed by position: the framework page
        # querysets are not there at all on a site without the framework, and a
        # fixed ``page_querysets[2]`` made that an IndexError -- a 500 on every
        # tag listing page rather than a listing without the framework's pages
        # in it.
        from .framework.pages import FrameworkContentPage, FrameworkMainPage

        through_models = {
            ContentPage: ContentPageTag,
            FrameworkMainPage: FrameworkMainPageTag,
            FrameworkContentPage: FrameworkContentPageTag,
        }
        page_querysets = self._page_listing_querysets(tag_ids=tag_ids, request=request)
        for page_queryset in page_querysets:
            through_model = through_models[page_queryset.model]
            page_ids = list(page_queryset.values_list("id", flat=True))
            if page_ids:
                available_tag_ids.update(
                    through_model.objects.filter(
                        content_object_id__in=page_ids
                    ).values_list("tag_id", flat=True)
                )

        return list(
            GovukTag.objects.filter(id__in=available_tag_ids).order_by("name", "slug")
        )

    def get_listing_queryset(
        self,
        *,
        selected_tag_id: int | None = None,
        selected_source_id: int | str | None = None,
        request=None,
    ) -> list[dict]:
        # Keep this as the single data-source entry point so external content and
        # tagged Wagtail pages remain filtered and sorted consistently.
        configured_tag_ids = self._configured_tag_ids()
        if not configured_tag_ids:
            return []

        selected_source_key = selected_source_id
        if isinstance(selected_source_key, str):
            selected_source_key = selected_source_key.strip()
            if not selected_source_key:
                selected_source_key = None
            elif selected_source_key != THIS_SITE_SOURCE_FILTER:
                selected_source_key = row_id_from_text(selected_source_key)

        external_queryset = self._external_listing_queryset(
            tag_ids=configured_tag_ids,
            request=request,
        )
        if selected_tag_id is not None:
            external_queryset = external_queryset.filter(tags__id=selected_tag_id)
        external_queryset = external_queryset.annotate(
            sort_updated=Coalesce(
                "updated_at",
                "created_at",
                "published_at",
                "last_seen_at",
                "first_seen_at",
            )
        )
        if selected_source_key == THIS_SITE_SOURCE_FILTER:
            external_queryset = external_queryset.none()
        elif isinstance(selected_source_key, int):
            external_queryset = external_queryset.filter(source_id=selected_source_key)

        listing_items: list[dict] = []
        for item in external_queryset:
            source_label = ""
            if item.source is not None:
                source_label = (item.source.name or item.source.url or "").strip()
            listing_items.append(
                {
                    "id": item.id,
                    "url": item.url,
                    "title": item.title,
                    "summary": item.summary,
                    "source": {"name": source_label} if source_label else None,
                    "tags": [tag.name for tag in item.tags.all()],
                    "private": item.private,
                    "metadata": item.metadata or {},
                    "updated_at": item.updated_at,
                    "created_at": item.created_at,
                    "published_at": item.published_at,
                    "last_seen_at": item.last_seen_at,
                    "sort_updated": item.sort_updated,
                }
            )

        this_site_source_label, _ = self._this_site_source_labels(request=request)
        if selected_source_key in {None, THIS_SITE_SOURCE_FILTER}:
            listing_items.extend(
                self._page_listing_items(
                    tag_ids=configured_tag_ids,
                    selected_tag_id=selected_tag_id,
                    request=request,
                    this_site_source_label=this_site_source_label,
                )
            )

        if self.sort_order == self.SortOrder.ALPHABETICAL:
            listing_items.sort(
                key=lambda item: (
                    (item.get("title") or item.get("url") or "").strip().lower(),
                    item["id"],
                ),
            )
        else:
            listing_items.sort(
                key=lambda item: (
                    item["sort_updated"].timestamp() if item["sort_updated"] else 0.0,
                    item["id"],
                ),
                reverse=True,
            )
        return listing_items

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)

        configured_tag_ids = self._configured_tag_ids()
        available_tags = self._available_filter_tags(
            tag_ids=configured_tag_ids,
            request=request,
        )
        selected_tag = None
        selected_tag_slug = ""
        if self.enable_tag_filter:
            selected_tag_slug = (request.GET.get("tag") or "").strip().lower()
            if selected_tag_slug:
                selected_tag = next(
                    (tag for tag in available_tags if tag.slug == selected_tag_slug),
                    None,
                )

        available_sources = []
        selected_source_id = ""
        selected_source_label = ""
        selected_tag_id = selected_tag.id if selected_tag is not None else None
        _, this_site_filter_label = self._this_site_source_labels(request=request)
        available_sources.append(
            {
                "id": THIS_SITE_SOURCE_FILTER,
                "label": this_site_filter_label,
            }
        )
        source_queryset = self._external_listing_queryset(
            tag_ids=configured_tag_ids,
            request=request,
        )
        if selected_tag_id is not None:
            source_queryset = source_queryset.filter(tags__id=selected_tag_id)
        source_rows = (
            source_queryset.exclude(source__isnull=True)
            .values("source_id", "source__name", "source__url")
            .distinct()
            .order_by("source__name", "source__url")
        )
        for source_row in source_rows:
            source_id = source_row["source_id"]
            if source_id is None:
                continue
            source_label = (
                source_row["source__name"] or source_row["source__url"] or ""
            ).strip()
            if not source_label:
                continue
            available_sources.append(
                {
                    "id": str(source_id),
                    "label": source_label,
                }
            )

        if self.enable_source_filter:
            selected_source_id = (request.GET.get("source") or "").strip()
            selected_source = next(
                (
                    source
                    for source in available_sources
                    if source["id"] == selected_source_id
                ),
                None,
            )
            if selected_source is not None:
                selected_source_label = selected_source["label"]
            else:
                selected_source_id = ""

        selected_source_key: int | str | None = None
        if selected_source_id == THIS_SITE_SOURCE_FILTER:
            selected_source_key = THIS_SITE_SOURCE_FILTER
        elif selected_source_id:
            selected_source_key = int(selected_source_id)
        listing_items = self.get_listing_queryset(
            selected_tag_id=selected_tag_id,
            selected_source_id=selected_source_key,
            request=request,
        )

        paginator = Paginator(listing_items, 15)
        context["listing_items"] = paginator.get_page(request.GET.get("page"))
        context["available_tags"] = available_tags
        context["available_sources"] = available_sources
        context["selected_tag"] = selected_tag
        context["selected_source_id"] = selected_source_id
        context["selected_source_label"] = selected_source_label
        return context
