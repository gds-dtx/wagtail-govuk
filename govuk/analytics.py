"""Google Analytics 4, as a cookies module (``govuk.cookies``)."""

from __future__ import annotations

from django.utils.safestring import mark_safe

from govuk.cookies import ANALYTICS, Cookie, Module, consented
from govuk.features import google_analytics_enabled


def _settings(site):
    from govuk.models import AnalyticsSettings

    return AnalyticsSettings.for_site(site)


def _is_on(site) -> bool:
    return _settings(site).is_on


def _cookies(site) -> list[Cookie]:
    container = _settings(site).measurement_id.removeprefix("G-") or "<ID>"
    return [
        Cookie("_ga", "Tells one visitor from another, so we can count how many people visit", "2 years"),
        Cookie(f"_ga_{container}", "Keeps track of your visit", "2 years"),
    ]


GOOGLE_ANALYTICS = Module(
    name="Google Analytics",
    settings_label="Settings > Analytics",
    category=ANALYTICS,
    description=mark_safe(
        '<p class="govuk-body">We use Google Analytics cookies to measure how you use this website.</p>'
        '<p class="govuk-body">These cookies collect information about:</p>'
        '<ul class="govuk-list govuk-list--bullet">'
        "<li>how you got to this site</li>"
        "<li>the pages you visit and how long you spend on each page</li>"
        "<li>what you click on while you’re visiting this site</li>"
        "</ul>"
        '<p class="govuk-body">We use the following Google Analytics cookies on this website:</p>'
    ),
    available=google_analytics_enabled,
    is_on=_is_on,
    cookies=_cookies,
)


def tag(request, site, cookie_settings) -> dict | None:
    """What analytics.js needs, or None where it is not loaded (off, or a preview)."""
    if site is None or getattr(request, "is_preview", False) or not GOOGLE_ANALYTICS.available():
        return None
    analytics_settings = _settings(site)
    if not analytics_settings.is_on:
        return None
    return {
        "measurement_id": analytics_settings.measurement_id,
        "consented": consented(request, cookie_settings, ANALYTICS),
        "remove_search_text": analytics_settings.remove_search_text,
    }
