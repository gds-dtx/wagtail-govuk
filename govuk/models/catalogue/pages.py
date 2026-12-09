"""The content catalogue's page types (``FEATURE_FLAGS["CATALOGUE"]``).

Tree: ``ContentMainPage`` > an entry page per layout > the pages within an
entry. ``ContentGroupPage``s sit beside the entries and list those that name
them in ``groups``: an entry may be in several groups, or none.
"""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.forms import CheckboxSelectMultiple, RadioSelect, Select
from django.http import Http404, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from modelcluster.contrib.taggit import ClusterTaggableManager
from modelcluster.fields import ParentalManyToManyField
from wagtail import blocks
from wagtail.admin.forms import WagtailAdminPageForm
from wagtail.admin.panels import FieldPanel, MultiFieldPanel, Panel
from wagtail.contrib.routable_page.models import RoutablePageMixin, path
from wagtail.fields import StreamField
from wagtail.locks import BaseLock
from wagtail.models import Page, PagePermissionTester

from govuk.catalogue import presentation
from govuk.features import catalogue_enabled

from ..blocks import ContentBodyBlock
from ..pages import (
    BaseContentPage,
    BreadcrumbMixin,
    CardTagOptionsMixin,
    ContentBodyContextMixin,
    HeroStyle,
    HeroStyleMixin,
)
from ..panels import base_content_panels, content_settings_panels, page_settings_panels
from .blocks import (
    CatalogueBodyBlock,
    PolicySectionBlock,
    SourcePartBlock,
    ToolLinkBlock,
)
from .vocabulary import CatalogueLayout

ENTRY_PAGE_TYPES = [
    "govuk.ContentEntryRequirementsPage",
    "govuk.ContentEntryPolicyPage",
    "govuk.ContentEntryGuidePage",
    "govuk.ContentEntryStepsPage",
    "govuk.ContentEntryToolPage",
    "govuk.ContentEntryGenericPage",
    "govuk.ContentEntryExternalPage",
]


def without_catalogue_pages(queryset):
    """Drop catalogue pages when the flag is off, so public listings never link to a 404.

    Not applied in the admin, where an editor needs to find a page to delete it.
    """
    if catalogue_enabled():
        return queryset
    return queryset.not_type(*catalogue_page_models())


def without_withdrawn_entries(queryset, path_field: str = "path"):
    """Drop withdrawn entries and the pages within them: still served, but not listed or searched."""
    within = Q()
    for model in entry_page_models():
        for tree_path in model.objects.filter(withdrawn=True).values_list("path", flat=True):
            within |= Q(**{f"{path_field}__startswith": tree_path})
    return queryset.exclude(within) if within else queryset


def catalogue_page_models() -> tuple:
    return (
        ContentMainPage,
        ContentGroupPage,
        *entry_page_models(),
        ContentRequirementPage,
        ContentStepPage,
        ContentGuidePage,
    )


def entry_page_models() -> tuple:
    return (
        ContentEntryRequirementsPage,
        ContentEntryPolicyPage,
        ContentEntryGuidePage,
        ContentEntryStepsPage,
        ContentEntryToolPage,
        ContentEntryGenericPage,
        ContentEntryExternalPage,
    )


def catalogue_type_labels(pages) -> dict[int, str]:
    """Type label ("Standard") by page id for the catalogue pages among ``pages``.

    Sub pages take their entry's label; non-catalogue pages are left out.
    """
    from .vocabulary import CatalogueType

    entry_models = entry_page_models()
    sub_page_models = (ContentRequirementPage, ContentStepPage, ContentGuidePage)
    entries = [page for page in pages if isinstance(page, entry_models)]
    sub_pages = [page for page in pages if isinstance(page, sub_page_models)]
    if not entries and not sub_pages:
        return {}

    labels = dict(CatalogueType.objects.values_list("pk", "label"))
    by_page = {page.pk: labels.get(page.entry_type_id, "") for page in entries}
    if sub_pages:
        ancestor_paths = {
            page.path[:end]
            for page in sub_pages
            for end in range(page.steplen, len(page.path), page.steplen)
        }
        by_path = {
            entry.path: labels.get(entry.entry_type_id, "")
            for entry in Page.objects.filter(path__in=ancestor_paths)
            .type(*entry_models)
            .specific()
        }
        for page in sub_pages:
            # The nearest entry above it: a guide page can sit deep in its guide.
            for end in range(len(page.path) - page.steplen, 0, -page.steplen):
                if page.path[:end] in by_path:
                    by_page[page.pk] = by_path[page.path[:end]]
                    break
    return by_page


class CatalogueFlagMixin:
    """Not creatable or served without the catalogue flag.

    ``serve`` 404s too because the page import bypasses ``can_create_at``.
    """

    @classmethod
    def can_create_at(cls, parent):
        return catalogue_enabled() and super().can_create_at(parent)

    @classmethod
    def can_exist_under(cls, parent):
        return catalogue_enabled() and super().can_exist_under(parent)

    def serve(self, request, *args, **kwargs):
        if not catalogue_enabled():
            raise Http404
        return super().serve(request, *args, **kwargs)


def sync_over(page):
    """The sync of the main page that is ``page`` or holds it, or None."""
    from .sync import CatalogueSync

    for row in CatalogueSync.objects.select_related("main_page"):
        if page.path.startswith(row.main_page.path):
            return row
    return None


class RepositoryLock(BaseLock):
    """A synced page changes in its repo, so no one can change it here."""

    def __init__(self, page, row):
        super().__init__(page)
        self.row = row

    def for_user(self, user):
        return True

    def get_message(self, user):
        return format_html(
            'This page is synced from <a href="{}">{}</a>. Change it there; the next sync brings it here.',
            f"https://github.com/{self.row.repository}",
            self.row.repository,
        )

    def get_locked_by(self, user):
        return "Synced from GitHub"

    def get_description(self, user):
        return f"No one can change it here while its catalogue syncs from {self.row.repository}"


class _SyncedPagePermissions(PagePermissionTester):
    """Viewing only. Editing stays allowed so the edit view opens, read-only under the lock."""

    def _no(self, *args, **kwargs):
        return False

    can_add_subpage = can_delete = can_unpublish = can_publish = can_submit_for_moderation = _no
    can_set_view_restrictions = can_unschedule = can_lock = can_unlock = can_publish_subpage = _no
    can_reorder_children = can_move = can_copy = can_move_to = can_copy_to = _no


class RepositoryManagedMixin:
    """Groups, entries and their pages: made and changed only by the sync while their main page has one."""

    @classmethod
    def can_create_at(cls, parent):
        return super().can_create_at(parent) and sync_over(parent) is None

    def synced_from(self):
        if not hasattr(self, "_synced_from"):
            self._synced_from = sync_over(self) if self.pk else None
        return self._synced_from

    def get_lock(self):
        row = self.synced_from()
        return RepositoryLock(self, row) if row else super().get_lock()

    def permissions_for_user(self, user):
        if self.synced_from():
            return _SyncedPagePermissions(user, self)
        return super().permissions_for_user(user)


class CatalogueToolsPanel(Panel):
    class BoundPanel(Panel.BoundPanel):
        template_name = "wagtailadmin/catalogue/tools_panel.html"

        def get_context_data(self, parent_context=None):
            context = super().get_context_data(parent_context)
            page = self.instance
            context["page"] = page
            if page and page.pk:
                from .sync import CatalogueSync

                context["import_url"] = reverse("govuk_catalogue_import", args=[page.pk])
                context["export_url"] = reverse("govuk_catalogue_export", args=[page.pk])
                context["sync_url"] = reverse("govuk_catalogue_sync", args=[page.pk])
                context["sync"] = CatalogueSync.objects.filter(main_page_id=page.pk).first()
            return context


class ContentMainPage(
    CatalogueFlagMixin,
    ContentBodyContextMixin,
    RoutablePageMixin,
    HeroStyleMixin,
    BreadcrumbMixin,
    CardTagOptionsMixin,
    BaseContentPage,
):
    parent_page_types = [
        "wagtailcore.Page",
        "govuk.ContentPage",
        "govuk.TagListingsPage",
        "govuk.FrameworkMainPage",
    ]
    # Its vocabularies are instance-wide.
    max_count = 1
    subpage_types = [
        "govuk.ContentGroupPage",
        *ENTRY_PAGE_TYPES,
        "govuk.ContentPage",
        "govuk.TagListingsPage",
    ]

    class AllContentLocation(models.TextChoices):
        ALL_PAGE = "all_page", "On a page of its own: .../this-page/all/"
        THIS_PAGE = "this_page", "At the bottom of this page"

    all_content_location = models.CharField(
        max_length=10,
        choices=AllContentLocation.choices,
        default=AllContentLocation.ALL_PAGE,
        verbose_name="Where all content is listed",
        help_text="Every entry, with its filters.",
    )

    template = "catalogue/main_page.html"
    tags = ClusterTaggableManager(through="govuk.ContentMainPageTag", blank=True)

    content_panels = base_content_panels() + [
        FieldPanel("all_content_location", widget=RadioSelect),
        CatalogueToolsPanel(heading="Catalogue import, export and sync"),
    ]
    settings_panels = content_settings_panels()

    class Meta:
        verbose_name = "content main page"

    @property
    def lists_all_here(self) -> bool:
        return catalogue_enabled() and self.all_content_location == self.AllContentLocation.THIS_PAGE

    def all_content_url(self, request=None) -> str:
        url = self.get_url(request) or ""
        if not url:
            return ""
        return f"{url}#{presentation.ALL_CONTENT_ID}" if self.lists_all_here else f"{url.rstrip('/')}/all/"

    @path("")
    def index_route(self, request, *args, **kwargs):
        # catalogue.js asks the page it is on for the counts.
        if self.lists_all_here and presentation.wants_counts(request):
            return presentation.counts_response(self.entries(), request)
        return super().index_route(request, *args, **kwargs)

    @path("all/")
    def serve_all(self, request):
        # Shadows a child page with the slug ``all``.
        if not catalogue_enabled():
            raise Http404
        if self.lists_all_here:
            # Temporary: the setting can be changed back. Keeps the filters.
            query = request.GET.urlencode()
            return HttpResponseRedirect(
                (self.get_url(request) or "/") + (f"?{query}" if query else "") + f"#{presentation.ALL_CONTENT_ID}"
            )
        if presentation.wants_counts(request):
            return presentation.counts_response(self.entries(), request)
        # "all" carries its heading in the content, not the main page's hero.
        self.hero_style = HeroStyle.NONE
        context = presentation.all_context(self, request)
        return self.render(request, template="catalogue/all_page.html", context_overrides=context)

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)
        if self.lists_all_here:
            context.update(presentation.all_listing_context(self, request))
        return context

    def entries(self):
        return presentation.live_entries(Page.objects.descendant_of(self))


class ContentGroupPage(RepositoryManagedMixin, CatalogueFlagMixin, Page):
    description = models.TextField(
        blank=True, help_text="Shown under the heading and on the group's card."
    )
    body = StreamField(
        ContentBodyBlock(),
        blank=True,
        use_json_field=True,
        verbose_name="Content blocks",
        help_text="Optional. Shown under the description, above the entries.",
    )

    parent_page_types = ["govuk.ContentMainPage"]
    subpage_types = []
    template = "catalogue/group_page.html"

    content_panels = Page.content_panels + [FieldPanel("description"), FieldPanel("body")]
    settings_panels = page_settings_panels()

    class Meta:
        verbose_name = "content group page"

    def serve(self, request, *args, **kwargs):
        if catalogue_enabled() and presentation.wants_counts(request):
            return presentation.counts_response(self.entries(), request)
        return super().serve(request, *args, **kwargs)

    def entries(self):
        # One relation per entry page type, so one subquery each.
        listed = Q()
        for model in entry_page_models():
            listed |= Q(pk__in=model.objects.filter(groups=self).values("pk"))
        return presentation.live_entries(Page.objects.filter(listed))

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)
        context.update(presentation.group_context(self, request))
        return context


def entry_type_field(layout: str | None = None):
    return models.ForeignKey(
        "govuk.CatalogueType",
        on_delete=models.PROTECT,
        related_name="+",
        limit_choices_to={"layout": layout} if layout else {},
        verbose_name="Type",
    )


class ContentEntryPageForm(WagtailAdminPageForm):
    """Offers only the groups of the entry's own catalogue."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "groups" not in self.fields:
            return
        main_page = self.parent_page or (self.instance.get_parent() if self.instance.pk else None)
        groups = ContentGroupPage.objects.none()
        if main_page is not None:
            groups = ContentGroupPage.objects.child_of(main_page).order_by("path")
        self.fields["groups"].queryset = groups


class ContentEntryPage(RepositoryManagedMixin, CatalogueFlagMixin, Page):
    layout: str = ""
    # False on the generic and external pages, which take any type.
    type_follows_layout = True

    short_description = models.CharField(
        max_length=180, help_text="One sentence, for the entry's card."
    )
    long_description = models.TextField(
        max_length=1200, help_text="The opening paragraph of the entry's front page."
    )
    entry_type = entry_type_field()
    primary = models.BooleanField(
        default=False,
        verbose_name="Primary",
        help_text="Listed first in its section, with a starred corner on its card.",
    )
    withdrawn = models.BooleanField(
        default=False, help_text="Its page stays, with a withdrawn notice, but it is not listed or searched."
    )
    groups = ParentalManyToManyField(
        "govuk.ContentGroupPage",
        related_name="+",
        blank=True,
        help_text="The groups it is listed in. In none, it is still in all content and search.",
    )
    scope = models.ForeignKey(
        "govuk.CatalogueScope", on_delete=models.PROTECT, related_name="+"
    )
    professions = ParentalManyToManyField("govuk.CatalogueProfession", related_name="+", blank=True)
    topics = ParentalManyToManyField("govuk.GovukTag", related_name="+", blank=True)
    owner_organisation = models.CharField(max_length=200, verbose_name="Organisation")
    owner_team = models.CharField(max_length=200, blank=True, verbose_name="Team")
    contact_email = models.EmailField(blank=True)
    contact_url = models.URLField(blank=True, verbose_name="Contact page")
    contact_slack = models.CharField(
        max_length=80, blank=True, verbose_name="Slack channel", help_text="Like #channel-name."
    )
    applies_to = models.TextField(
        max_length=300, blank=True, verbose_name="Who it is for", help_text="One sentence."
    )
    source_name = models.CharField(
        max_length=80, blank=True, help_text="Where it is published, such as GOV.UK."
    )
    source_url = models.URLField(max_length=500, blank=True, verbose_name="Source address")
    version = models.CharField(max_length=40, blank=True)
    effective_from = models.DateField(null=True, blank=True)
    last_reviewed_on = models.DateField(null=True, blank=True)
    next_review_on = models.DateField(null=True, blank=True)
    related_entries = StreamField(
        [("entry", blocks.PageChooserBlock(page_type=ENTRY_PAGE_TYPES))],
        blank=True,
        use_json_field=True,
        verbose_name="Related entries",
    )

    parent_page_types = ["govuk.ContentMainPage"]
    settings_panels = page_settings_panels()
    base_form_class = ContentEntryPageForm

    class Meta:
        abstract = True

    @classmethod
    def entry_panels(
        cls, *layout_panels, layout: str = "", type_help: str = "", source_panels: tuple = ()
    ) -> list:
        """The entry's panels, with ``layout_panels`` for its content."""
        if not type_help:
            type_help = (
                f"Only the types that use the {layout} layout. "
                "Add one in Content catalogue › Types."
                if layout
                else "Any type: an external entry links straight to its source."
            )
        return Page.content_panels + [
            MultiFieldPanel(
                [
                    # A Select, as the snippet chooser ignores limit_choices_to.
                    FieldPanel("entry_type", widget=Select, help_text=type_help),
                    FieldPanel("groups", widget=CheckboxSelectMultiple),
                    FieldPanel("short_description"),
                    FieldPanel("long_description"),
                    FieldPanel("primary"),
                    FieldPanel("withdrawn"),
                ],
                heading="Entry",
            ),
            MultiFieldPanel(
                [
                    FieldPanel("scope"),
                    FieldPanel("professions", widget=CheckboxSelectMultiple),
                    FieldPanel("topics", widget=CheckboxSelectMultiple),
                ],
                heading="Filters",
            ),
            MultiFieldPanel(
                [
                    FieldPanel("owner_organisation"),
                    FieldPanel("owner_team"),
                    FieldPanel("contact_email"),
                    FieldPanel("contact_url"),
                    FieldPanel("contact_slack"),
                    FieldPanel("applies_to"),
                ],
                heading="Owner",
            ),
            *layout_panels,
            MultiFieldPanel(
                [
                    FieldPanel("version"),
                    FieldPanel("effective_from"),
                    FieldPanel("last_reviewed_on"),
                    FieldPanel("next_review_on"),
                ],
                heading="Version and review",
            ),
            MultiFieldPanel(
                [FieldPanel("source_name"), FieldPanel("source_url"), *source_panels],
                heading="Source",
            ),
            FieldPanel("related_entries"),
        ]

    def clean(self):
        super().clean()
        if (
            self.type_follows_layout
            and self.entry_type_id
            and self.layout
            and self.entry_type.layout != self.layout
        ):
            raise ValidationError(
                {"entry_type": f"Choose a type that uses the {self.layout} layout."}
            )

    def save(self, *args, **kwargs):
        # Search matches on search_description.
        if not self.search_description:
            self.search_description = self.short_description
        return super().save(*args, **kwargs)

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)
        context.update(presentation.entry_context(self, request, document=self))
        return context

    def serve(self, request, *args, **kwargs):
        response = super().serve(request, *args, **kwargs)
        return presentation.with_image_policy(response)


class ContentEntryRequirementsPage(ContentEntryPage):
    """A standard or principles: an introduction, then numbered points, each a page."""

    layout = CatalogueLayout.REQUIREMENTS
    entry_type = entry_type_field(CatalogueLayout.REQUIREMENTS)
    body = StreamField(
        CatalogueBodyBlock(), blank=True, use_json_field=True,
        verbose_name="Introduction", help_text="Before the numbered points.",
    )
    closing_body = StreamField(
        CatalogueBodyBlock(), blank=True, use_json_field=True,
        verbose_name="After the points",
    )

    subpage_types = ["govuk.ContentRequirementPage"]
    template = "catalogue/layouts/requirements.html"
    content_panels = ContentEntryPage.entry_panels(FieldPanel("body"), FieldPanel("closing_body"), layout=layout)

    class Meta:
        verbose_name = "catalogue entry: requirements"


class ContentEntryPolicyPage(ContentEntryPage):
    """A policy: an introduction, then numbered sections in an accordion."""

    layout = CatalogueLayout.POLICY
    entry_type = entry_type_field(CatalogueLayout.POLICY)
    body = StreamField(
        CatalogueBodyBlock(), blank=True, use_json_field=True, verbose_name="Introduction"
    )
    sections = StreamField(
        [("section", PolicySectionBlock())], blank=True, use_json_field=True,
        help_text="Numbered in this order.",
    )

    subpage_types = []
    template = "catalogue/layouts/policy.html"
    content_panels = ContentEntryPage.entry_panels(FieldPanel("body"), FieldPanel("sections"), layout=layout)

    class Meta:
        verbose_name = "catalogue entry: policy"


class ContentEntryGuidePage(ContentEntryPage):
    """Guidance or a strategy: a front page, and a handbook of pages beneath it."""

    layout = CatalogueLayout.GUIDE
    entry_type = entry_type_field(CatalogueLayout.GUIDE)
    body = StreamField(CatalogueBodyBlock(), blank=True, use_json_field=True)

    subpage_types = ["govuk.ContentGuidePage"]
    template = "catalogue/layouts/guide.html"
    content_panels = ContentEntryPage.entry_panels(FieldPanel("body"), layout=layout)

    class Meta:
        verbose_name = "catalogue entry: guide"


class ContentEntryStepsPage(ContentEntryPage):
    """A method: numbered step pages, and reference pages beside them."""

    layout = CatalogueLayout.STEPS
    entry_type = entry_type_field(CatalogueLayout.STEPS)
    body = StreamField(CatalogueBodyBlock(), blank=True, use_json_field=True)

    subpage_types = ["govuk.ContentStepPage", "govuk.ContentGuidePage"]
    template = "catalogue/layouts/steps.html"
    content_panels = ContentEntryPage.entry_panels(FieldPanel("body"), layout=layout)

    class Meta:
        verbose_name = "catalogue entry: steps"


class ContentEntryToolPage(ContentEntryPage):
    """A resource or product: what it is, and links to use it."""

    layout = CatalogueLayout.TOOL
    entry_type = entry_type_field(CatalogueLayout.TOOL)
    links = StreamField([("link", ToolLinkBlock())], blank=True, use_json_field=True)

    subpage_types = []
    template = "catalogue/layouts/tool.html"
    content_panels = ContentEntryPage.entry_panels(FieldPanel("links"), layout=layout)

    class Meta:
        verbose_name = "catalogue entry: tool"


class ContentEntryGenericPage(ContentEntryPage):
    """An entry of any type, its body laid out as a content page's."""

    layout = CatalogueLayout.GENERIC
    type_follows_layout = False
    entry_type = entry_type_field()
    body = StreamField(CatalogueBodyBlock(), blank=True, use_json_field=True)

    subpage_types = []
    template = "catalogue/layouts/generic.html"
    content_panels = ContentEntryPage.entry_panels(
        FieldPanel("body"),
        type_help="Any type: this page lays it out freely, whatever its type's own layout.",
    )

    class Meta:
        verbose_name = "catalogue entry: generic"


class SourceTextPanel(Panel):
    """The content index's last fetch of an external entry's source, with a fetch link."""

    class BoundPanel(Panel.BoundPanel):
        template_name = "wagtailadmin/catalogue/source_text_panel.html"

        def is_shown(self):
            from govuk.features import content_index_enabled

            return content_index_enabled() and super().is_shown()

        def get_context_data(self, parent_context=None):
            from govuk.content_index.tree import entry_tree

            from ..content_index import HarvestedSource

            context = super().get_context_data(parent_context)
            page = self.instance
            tree = entry_tree(page) if page.source_url else []
            rows = HarvestedSource.objects.in_bulk([item.url for item in tree], field_name="url")
            context["source"] = rows.get(page.source_url)
            if len(tree) > 1:
                pages = [
                    {"url": item.url, "title": item.path[-1] if item.path else "", "row": rows.get(item.url)}
                    for item in tree[1:]
                ]
                # Those with no text first, where an editor would look.
                pages.sort(key=lambda item: bool(item["row"] and item["row"].sections))
                context["pages"] = pages
                context["pages_held"] = sum(1 for item in pages if item["row"] and item["row"].sections)
            if page.pk and page.source_url:
                context["fetch_url"] = reverse("govuk_catalogue_fetch_source", args=[page.pk])
            return context


class ContentEntryExternalPage(ContentEntryPage):
    """An entry published elsewhere: its card and URL go to the source."""

    source_parts = StreamField(
        [("part", SourcePartBlock())],
        blank=True,
        use_json_field=True,
        verbose_name="Parts",
        help_text=(
            "Other pages whose text belongs to this entry, such as the points of a code of "
            "practice. GOV.UK's attachments, collections and Service Manual guides are "
            "found without listing them."
        ),
    )

    subpage_types = []
    content_panels = ContentEntryPage.entry_panels(
        SourceTextPanel(heading="Source text"), source_panels=(FieldPanel("source_parts"),)
    )

    class Meta:
        verbose_name = "catalogue entry: external"

    def clean(self):
        super().clean()
        if not self.source_url:
            raise ValidationError({"source_url": "An external entry needs its source's address."})

    def serve(self, request, *args, **kwargs):
        if not catalogue_enabled():
            raise Http404
        return HttpResponseRedirect(self.source_url)


class ContentEntrySubPage(RepositoryManagedMixin, CatalogueFlagMixin, Page):
    body = StreamField(CatalogueBodyBlock(), blank=True, use_json_field=True)

    # The repo file it was made from: a sync matches the page by it, wherever the file moves.
    source_path = models.CharField(max_length=500, blank=True, editable=False)

    subpage_types = []
    settings_panels = page_settings_panels()

    class Meta:
        abstract = True

    @property
    def entry_page(self):
        """The nearest entry ancestor."""
        ancestor = (
            Page.objects.ancestor_of(self).type(*entry_page_models()).order_by("-depth").first()
        )
        return ancestor.specific if ancestor else None

    def get_template(self, request, *args, **kwargs):
        entry = self.entry_page
        return entry.template if entry else super().get_template(request, *args, **kwargs)

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)
        entry = self.entry_page
        if entry is not None:
            context.update(presentation.entry_context(entry, request, document=self))
        return context

    def serve(self, request, *args, **kwargs):
        response = super().serve(request, *args, **kwargs)
        return presentation.with_image_policy(response)


class ContentRequirementPage(ContentEntrySubPage):
    """One point of a standard, numbered by tree order."""

    summary = models.TextField(
        max_length=300, blank=True, help_text="Its line in the standard's list of points."
    )

    parent_page_types = ["govuk.ContentEntryRequirementsPage"]
    content_panels = Page.content_panels + [FieldPanel("summary"), FieldPanel("body")]

    class Meta:
        verbose_name = "catalogue requirement"


class ContentStepPage(ContentEntrySubPage):
    """One step of a method, numbered by tree order."""

    summary = models.TextField(
        max_length=300, blank=True, help_text="Its line in the method's list of steps."
    )

    parent_page_types = ["govuk.ContentEntryStepsPage"]
    content_panels = Page.content_panels + [FieldPanel("summary"), FieldPanel("body")]

    class Meta:
        verbose_name = "catalogue step"


class ContentGuidePage(ContentEntrySubPage):
    """A page of a guide (to any depth), or a method's reference page."""

    parent_page_types = [
        "govuk.ContentEntryGuidePage",
        "govuk.ContentGuidePage",
        "govuk.ContentEntryStepsPage",
    ]
    subpage_types = ["govuk.ContentGuidePage"]
    content_panels = Page.content_panels + [FieldPanel("body")]

    class Meta:
        verbose_name = "catalogue guide page"
