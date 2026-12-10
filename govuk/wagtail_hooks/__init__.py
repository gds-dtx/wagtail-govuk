"""The ``govuk`` app's Wagtail hooks, split into a package by concern.

Wagtail auto-discovers ``govuk.wagtail_hooks`` and imports it once at startup.
Registration happens as a side effect of that import, so this ``__init__`` must
pull in every submodule for its hooks to fire:

* ``rich_text`` -- the GOV.UK button, inset-text and line-break rich-text
  features, plus the ``register_rich_text_features`` hook.
* ``viewsets`` -- the snippet viewsets (tags, external content, the Capability
  Framework group, feedback). The classes are defined here; the imperative
  registration below decides which are switched on.
* ``admin_jobs`` -- stepping and stopping long admin jobs (``govuk.admin_jobs``).
* ``content_index`` -- Content catalogue › Index: the content index's state and jobs.
* ``admin_views`` -- the pages import/export, content-discovery and EdDSA-key
  admin views, and the ``register_admin_menu_item`` / ``register_admin_urls`` /
  ``register_reports_menu_item`` hooks.

Names other modules and tests read off ``govuk.wagtail_hooks`` are re-exported
here so the split is invisible to callers.
"""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from wagtail import hooks
from wagtail.contrib.settings.models import register_setting
from wagtail.snippets.models import register_snippet

from govuk.features import catalogue_enabled, google_analytics_enabled
from govuk.models import (
    AnalyticsSettings,
    CapabilityFrameworkWordingSettings,
    FeedbackSettings,
    SidebarSettings,
)

from . import admin_jobs, admin_views, catalogue, content_index  # noqa: F401  (imported for their hook registrations)
from .rich_text import (
    GOVUK_BUTTON_ENTITY_TYPE,
    GOVUK_BUTTON_FEATURE,
    GOVUK_BUTTON_LINKTYPE,
    INSET_TEXT_BLOCK_TYPE,
    INSET_TEXT_FEATURE,
    LINE_BREAK_FEATURE,
    _wrap_table_in_scroll_region,
    register_govuk_button_rich_text_features,
)
from .viewsets import (
    CapabilityFrameworkViewSetGroup,
    ContentCatalogueViewSetGroup,
    ExternalContentItemViewSet,
    FeedbackIndexView,
    FeedbackViewSet,
    GovukChangelogEntryViewSet,
    GovukRoleViewSet,
    GovukSkillViewSet,
    GovukTagForm,
    GovukTagViewSet,
)

__all__ = [
    "CapabilityFrameworkViewSetGroup",
    "ContentCatalogueViewSetGroup",
    "CapabilityFrameworkWordingSettings",
    "ExternalContentItemViewSet",
    "FeedbackIndexView",
    "FeedbackViewSet",
    "GOVUK_BUTTON_ENTITY_TYPE",
    "GOVUK_BUTTON_FEATURE",
    "GOVUK_BUTTON_LINKTYPE",
    "GovukChangelogEntryViewSet",
    "GovukRoleViewSet",
    "GovukSkillViewSet",
    "GovukTagForm",
    "GovukTagViewSet",
    "INSET_TEXT_BLOCK_TYPE",
    "INSET_TEXT_FEATURE",
    "LINE_BREAK_FEATURE",
    "SidebarSettings",
    "_wrap_table_in_scroll_region",
    "register_govuk_button_rich_text_features",
]


def _register_snippet_if_needed(viewset):
    try:
        register_snippet(viewset)
    except ImproperlyConfigured as exc:
        if "already registered as a snippet" not in str(exc):
            raise


_register_snippet_if_needed(GovukTagViewSet)
_register_snippet_if_needed(ExternalContentItemViewSet)
if settings.FEATURE_FLAGS.get("SKILLS"):
    # One "Capability framework" menu with Skills, Roles and Changelog under it,
    # rather than three top-level items. Registering the group registers all
    # three viewsets (their models, views and URLs) too.
    _register_snippet_if_needed(CapabilityFrameworkViewSetGroup)
    # Still registered as a site setting so its edit view, permissions and URL
    # exist; the group adds it to its own menu and the hook below takes it out
    # of the Settings menu so it lives in one place.
    register_setting(CapabilityFrameworkWordingSettings, icon="edit")
    register_setting(SidebarSettings, icon="list-ul")

    _framework_settings_models = (CapabilityFrameworkWordingSettings, SidebarSettings)

    @hooks.register("construct_settings_menu")
    def hide_framework_settings_from_settings_menu(request, menu_items):
        menu_items[:] = [
            item
            for item in menu_items
            if getattr(item, "model", None) not in _framework_settings_models
        ]

if settings.FEATURE_FLAGS.get("FEEDBACK"):
    _register_snippet_if_needed(FeedbackViewSet)
    register_setting(FeedbackSettings, icon="mail", order=9)
if catalogue_enabled():
    _register_snippet_if_needed(ContentCatalogueViewSetGroup)
if google_analytics_enabled():
    register_setting(AnalyticsSettings, icon="view", order=7)
