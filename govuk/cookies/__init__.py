"""Cookies that need consent: on while any module setting them is on.

Each module names its consent category and the cookies it sets; the banner,
/cookies/ and Settings > Cookies are all built from that, so a new module
joins them by being listed in ``modules()``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from django.conf import settings
from django.urls import reverse

POLICY_COOKIE = "cookies_policy"
POLICY_MAX_AGE = 60 * 60 * 24 * 365
# ?cookie_consent= after a choice is posted without JavaScript; analytics.js strips it.
CONFIRMATION_PARAMETER = "cookie_consent"


@dataclass(frozen=True)
class Cookie:
    name: str
    purpose: str
    expires: str


@dataclass(frozen=True)
class Category:
    key: str
    noun: str  # "Accept <noun> cookies"
    heading: str
    question: str
    yes_label: str
    no_label: str


@dataclass(frozen=True)
class Module:
    name: str
    settings_label: str
    category: Category
    description: str  # HTML, written here rather than by editors
    available: Callable[[], bool]  # its feature flag
    is_on: Callable[[object], bool]  # for a site
    cookies: Callable[[object], list[Cookie]]  # for a site


ANALYTICS = Category(
    key="analytics",
    noun="analytics",
    heading="Cookies that measure website use",
    question="Do you allow cookies that measure website use?",
    yes_label="Use cookies that measure my website use",
    no_label="Do not use cookies that measure my website use",
)


def modules() -> list[Module]:
    from govuk.analytics import GOOGLE_ANALYTICS

    return [module for module in (GOOGLE_ANALYTICS,) if module.available()]


def modules_on(site) -> list[Module]:
    if site is None:
        return []
    return [module for module in modules() if module.is_on(site)]


def categories_on(site) -> list[Category]:
    return list(dict.fromkeys(module.category for module in modules_on(site)))


def _duration(seconds: int) -> str:
    day = 60 * 60 * 24
    for unit, size in (("year", 365 * day), ("week", 7 * day), ("day", day), ("hour", 60 * 60)):
        if seconds >= size and seconds % size == 0:
            break
    else:
        unit, size = "minute", 60
    count = max(1, round(seconds / size))
    return f"{count} {unit}{'' if count == 1 else 's'}"


def essential_cookies() -> list[Cookie]:
    return [
        Cookie(POLICY_COOKIE, "Saves your cookie settings", _duration(POLICY_MAX_AGE)),
        Cookie(
            settings.CSRF_COOKIE_NAME,
            "Stops other websites sending forms to this service on your behalf",
            _duration(settings.CSRF_COOKIE_AGE),
        ),
        Cookie(settings.SESSION_COOKIE_NAME, "Keeps you signed in", _duration(settings.SESSION_COOKIE_AGE)),
        Cookie("messages", "Shows you a message once, for example after you sign in", "When you close your browser"),
    ]


def read_policy(request, version: int) -> dict[str, bool] | None:
    """The reader's choices, or None if they have not chosen since ``version``.

    Stored as ``<version>|<category>:yes|...``: characters a cookie value takes
    without quoting.
    """
    version_part, *parts = request.COOKIES.get(POLICY_COOKIE, "").split("|")
    if version_part != str(version):
        return None
    choices = {}
    for part in parts:
        key, _, value = part.partition(":")
        if value in ("yes", "no"):
            choices[key] = value == "yes"
    return choices


def write_policy(response, version: int, choices: dict[str, bool]) -> None:
    value = "|".join([str(version), *(f"{key}:{'yes' if on else 'no'}" for key, on in sorted(choices.items()))])
    response.set_cookie(
        POLICY_COOKIE,
        value,
        max_age=POLICY_MAX_AGE,
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )


def consented(request, cookie_settings, category: Category) -> bool:
    return bool((read_policy(request, cookie_settings.consent_version) or {}).get(category.key))


def banner(request, site, cookie_settings) -> dict | None:
    """The banner's wording and state, or None when it is not shown.

    Not on /cookies/ itself, which holds the same choice.
    """
    categories = categories_on(site)
    if not categories or request.path == reverse("govuk_cookies"):
        return None
    choices = read_policy(request, cookie_settings.consent_version) or {}
    confirmation = request.GET.get(CONFIRMATION_PARAMETER)
    if confirmation not in ("accepted", "rejected") or not choices:
        confirmation = None
        if all(category.key in choices for category in categories):
            return None
    return {
        "heading": cookie_settings.banner_heading or f"Cookies on {site.site_name or 'this service'}",
        "body": cookie_settings.banner_body_or_default,
        "messages": [
            ("accepted", cookie_settings.accepted_message_or_default),
            ("rejected", cookie_settings.rejected_message_or_default),
        ],
        "noun": categories[0].noun if len(categories) == 1 else "additional",
        "confirmation": confirmation,
    }
