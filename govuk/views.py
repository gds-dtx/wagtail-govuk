import logging
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import logout as django_logout
from django.contrib.auth.decorators import login_required
from django.contrib.staticfiles.views import serve as staticfiles_serve
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
    HttpResponseServerError,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from wagtail.models import Site

from govuk import rate_limit
from govuk.capability_framework import csv_downloads
from govuk.features import ai_enabled
from govuk.feedback.forms import FeedbackForm, form_entries
from govuk.models import (
    CustomiseSettings,
    EdDSAKeySettings,
    Feedback,
    FeedbackSettings,
    MCPConsent,
    PageUsefulnessVote,
    SearchSettings,
)
from govuk.oidc import (
    ADMIN_OIDC_NEXT_URL_KEY,
    OIDC_ID_TOKEN_SESSION_KEY,
    build_oidc_login_url,
    build_oidc_logout_url,
    oidc_callback as allauth_oidc_callback,
    oidc_login as allauth_oidc_login,
    safe_oidc_next_url,
)
from govuk.search_backend import search_backend

# Every "Is this page useful?" answer is one line on this logger, which the
# JSON formatter carries to CloudWatch alongside every other request.
page_feedback_logger = logging.getLogger("govuk.page_feedback")
logger = logging.getLogger(__name__)

PAGE_FEEDBACK_ANSWERS = ("yes", "no")


@login_required
def profile_view(request):
    return render(
        request,
        "accounts/profile.html",
        {
            "auth_id_token": request.session.get(OIDC_ID_TOKEN_SESSION_KEY),
            # None hides the section: there is no MCP server without the AI features.
            "mcp_apps": MCPConsent.objects.filter(user=request.user).count() if ai_enabled() else None,
        },
    )


def assets_alias_view(request, path):
    return staticfiles_serve(request, f"assets/{path}", insecure=True)


def _customise_settings_for_request(request) -> CustomiseSettings:
    site = Site.find_for_request(request)
    if site is None:
        raise Http404
    return CustomiseSettings.for_site(site)


def _search_settings_for_request(request) -> SearchSettings:
    site = Site.find_for_request(request)
    if site is None:
        raise Http404
    return SearchSettings.for_site(site)


def _eddsa_key_settings_for_request(request) -> EdDSAKeySettings:
    site = Site.find_for_request(request)
    if site is None:
        raise Http404
    return EdDSAKeySettings.for_site(site)


@require_http_methods(["GET", "HEAD"])
def custom_css_view(request):
    custom_css = _customise_settings_for_request(request).render_custom_css()
    if not custom_css:
        raise Http404

    return HttpResponse(custom_css, content_type="text/css; charset=utf-8")


@require_http_methods(["GET", "HEAD"])
def jwks_view(request):
    jwks_keys = _eddsa_key_settings_for_request(request).build_jwks_keys()
    if not jwks_keys:
        raise Http404

    return JsonResponse(
        {"keys": jwks_keys}, json_dumps_params={"indent": 2, "sort_keys": True}
    )


def _page_numbers(results) -> list[dict]:
    """The numbers the pagination offers, eliding a long run of pages.

    The Design System's pagination shows the first and last page, the current
    one and its neighbours, and an ellipsis for the rest.
    """
    paginator = getattr(results, "paginator", None)
    if paginator is None or paginator.num_pages < 2:
        return []

    numbers = []
    for entry in paginator.get_elided_page_range(
        results.number, on_each_side=1, on_ends=1
    ):
        if isinstance(entry, int):
            numbers.append(
                {
                    "number": entry,
                    "is_current": entry == results.number,
                    "is_ellipsis": False,
                }
            )
        else:
            numbers.append({"number": "", "is_current": False, "is_ellipsis": True})
    return numbers


def _pagination_query(query: str, tag: str, source: str) -> str:
    """The query string a page link carries, so that paging keeps the search
    and any filters the reader has chosen.

    The filters the search settled on rather than the ones asked for: a tag
    that matches nothing is dropped before the results are built, and carrying
    it on into the page links would show a filtered URL over unfiltered
    results.
    """
    return urlencode(
        {
            name: value
            for name, value in (("query", query), ("tag", tag), ("source", source))
            if value
        }
    )


# CSRF-exempt: AI search only redirects a POST to its GET, and a token in every
# page would stop CloudFront caching them.
@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def search_view(request):
    search_settings = _search_settings_for_request(request)
    if search_settings.ai_search_on:
        from govuk.ai_search.views import search_page

        return search_page(request, search_settings)
    if request.method == "POST":
        return HttpResponseNotAllowed(["GET", "HEAD"])
    # When free-text results are turned off in Settings > Search, the box keeps
    # its jump-to-a-role/skill/page suggestions (search_suggest_view) but the
    # results page itself is not served, so a submitted or bookmarked
    # /search/?query= URL 404s rather than showing a listing.
    if not search_settings.enable_search_results_page:
        raise Http404
    query = (request.GET.get("query") or "").strip()
    page_number = request.GET.get("page", 1)
    selected_tag = (request.GET.get("tag") or "").strip().lower()
    selected_source = (request.GET.get("source") or "").strip()
    site = Site.find_for_request(request)

    results = search_backend.search(
        query=query,
        filters={
            "request": request,
            "site": site,
            "live": True,
            "public": not request.user.is_authenticated,
            "tag": selected_tag,
            "source": selected_source,
        },
        page=page_number,
    )
    return render(
        request,
        "search/results.html",
        {
            "query": query,
            "results": results,
            "page_numbers": _page_numbers(results),
            "pagination_query": _pagination_query(
                query,
                (getattr(results, "selected_tag", None) or {}).get("key", ""),
                getattr(results, "selected_source_id", ""),
            ),
            "available_tags": getattr(results, "available_tags", []),
            "available_sources": getattr(results, "available_sources", []),
            "selected_tag": getattr(results, "selected_tag", None),
            "selected_source_id": getattr(results, "selected_source_id", ""),
            "selected_source_label": getattr(results, "selected_source_label", ""),
        },
    )


SUGGESTION_MIN_LENGTH = 2
SUGGESTION_LIMIT = 10


@require_http_methods(["GET", "HEAD"])
def search_suggest_view(request):
    """Suggestions for the header search box as the reader types.

    A JSON list of ``{"text", "link", "type"}``, roles first, then skills, then
    supporting pages, then catalogue entries, at most ten -- the shape the live
    service's autocomplete consumed, so the box can behave as it does there.
    Each entry is the same result the results page would show for the same
    query, from the same backend and the same ranking, only regrouped by kind:
    a role links to its page, a skill to its section of the A to Z, a page to
    itself. Catalogue entries carry their own type and come last so they do not
    crowd out the site's own pages.
    External content is left out: suggestions are roles, skills and the site's
    own pages.

    Two characters or fewer suggest nothing rather than everything. ``query``
    is accepted as well as ``q`` so the same URL answers the results page's
    parameter name.
    """
    query = (request.GET.get("q") or request.GET.get("query") or "").strip()
    if len(query) < SUGGESTION_MIN_LENGTH:
        response = JsonResponse([], safe=False)
    else:
        site = Site.find_for_request(request)
        results = search_backend.search(
            query=query,
            filters={
                "request": request,
                "site": site,
                "live": True,
                "public": not request.user.is_authenticated,
            },
            page=1,
        )
        grouped: dict[str, list[dict[str, str]]] = {
            "Role": [], "Skill": [], "Page": [], "Catalogue": [],
        }
        # Every match, not one page: a weaker site page must still beat the catalogue.
        for item in results.paginator.object_list:
            if item.is_external or not item.url:
                continue
            if item.is_catalogue:
                group, kind = "Catalogue", item.result_type or "Page"
            elif item.result_type in ("Role", "Skill"):
                group = kind = item.result_type
            else:
                group = kind = "Page"
            grouped[group].append({"text": item.title, "link": item.url, "type": kind})
        suggestions = [item for group in grouped.values() for item in group][:SUGGESTION_LIMIT]
        response = JsonResponse(suggestions, safe=False)
    # What a signed-in editor sees can differ from what the public sees, and
    # content changes as editors work, so nothing on the path keeps a copy.
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["GET", "HEAD"])
def framework_csv_view(request, name):
    """One of the framework's published CSVs, built from the content asked for.

    Generated at request time rather than kept as a file, so the download is
    the published content by construction and cannot drift from it.
    """
    if not settings.FEATURE_FLAGS.get("SKILLS"):
        raise Http404
    try:
        label, write = csv_downloads.FRAMEWORK_CSV_DOWNLOADS[name]
    except KeyError:
        raise Http404

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    stamp = timezone.now().date().isoformat()
    response["Content-Disposition"] = (
        f'attachment; filename="{label} - {stamp}.csv"'
    )
    write(response)
    return response


BARE_SERVER_ERROR_HTML = (
    "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<title>Sorry, there is a problem with the service</title></head>"
    "<body><h1>Sorry, there is a problem with the service</h1>"
    "<p>Try again later.</p></body></html>"
)


def server_error(request):
    """The GOV.UK problem-with-the-service page, as branded as the moment allows.

    Django's own 500 handler renders the template without the request, so the
    page could never carry the site's header or contact details. Rendering
    with the request restores those -- and when the problem is deep enough
    that even this template cannot render (the database gone, say), the bare
    page below still answers rather than a blank error.
    """
    try:
        return render(request, "500.html", status=500)
    except Exception:
        return HttpResponseServerError(BARE_SERVER_ERROR_HTML)


def _page_feedback_return_path(request, value: str | None) -> str:
    """The page the answer came from, or the site root if it cannot be trusted.

    The form posts the page's own path so the answer can be counted against
    it and the reader sent back there without JavaScript. It is visitor input,
    so only a local absolute path is accepted -- a scheme, a host, a
    protocol-relative ``//`` or a control character all fall back to ``/``
    rather than becoming an open redirect.
    """
    path = (value or "").strip()[:500]
    if not path.startswith("/") or path.startswith("//"):
        return "/"
    if any(character in path for character in "\r\n\x00 \\"):
        return "/"
    if not url_has_allowed_host_and_scheme(
        path, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return "/"
    return path.split("?", 1)[0].split("#", 1)[0]


@require_POST
def page_feedback_view(request):
    """Record a yes or no to "Is this page useful?" and send the reader back.

    Answers the component in ``includes/page_feedback.html``. With JavaScript
    the form is posted in the background and the page shows its thank-you
    without moving; without it the browser posts here and is redirected back
    to the same page with ``?page_feedback=sent`` so the template can show the
    same thank-you. Only sites that have switched the prompt on answer at all.
    """
    site = Site.find_for_request(request)
    customise_settings = (
        CustomiseSettings.objects.filter(site=site).first() if site else None
    )
    if customise_settings is None or not customise_settings.show_page_feedback_prompt:
        raise Http404

    answer = (request.POST.get("answer") or "").strip().lower()
    if answer not in PAGE_FEEDBACK_ANSWERS:
        return HttpResponseBadRequest("answer must be yes or no")

    path = _page_feedback_return_path(request, request.POST.get("page"))
    page_feedback_logger.info(
        "Page feedback",
        extra={
            "page_feedback_answer": answer,
            "page_feedback_path": path,
            "site_hostname": site.hostname,
        },
    )
    PageUsefulnessVote.objects.create(answer=answer, path=path, site=site)

    if request.headers.get("X-Requested-With") == "fetch":
        return HttpResponse(status=204)
    response = HttpResponseRedirect(f"{path}?page_feedback=sent#page-feedback")
    response.status_code = 303
    return response


def _normalised_referrer(value: str | None) -> str:
    return (value or "").strip()[:500]


def _user_display_name(user) -> str:
    full_name = user.get_full_name().strip()
    if full_name:
        return full_name
    username = getattr(user, "get_username", lambda: "")()
    return (username or "").strip()


def _is_mobile_user_agent(user_agent: str) -> bool:
    lowered = user_agent.lower()
    return any(
        token in lowered
        for token in (
            "android",
            "blackberry",
            "iphone",
            "ipad",
            "ipod",
            "mobile",
            "phone",
            "tablet",
            "windows phone",
        )
    )


def _browser_from_user_agent(user_agent: str) -> str:
    lowered = user_agent.lower()
    if "edg/" in lowered:
        return "Microsoft Edge"
    if "opr/" in lowered or "opera/" in lowered:
        return "Opera"
    if "chrome/" in lowered and "chromium/" not in lowered:
        return "Chrome"
    if "firefox/" in lowered:
        return "Firefox"
    if "safari/" in lowered and "chrome/" not in lowered:
        return "Safari"
    if "msie" in lowered or "trident/" in lowered:
        return "Internet Explorer"
    return "Unknown"


def _feedback_sign_in_url(request, referrer: str) -> str:
    feedback_url = request.path
    if referrer:
        feedback_url = f"{feedback_url}?{urlencode({'referrer': referrer})}"
    return f"{settings.LOGIN_URL}?{urlencode({'next': feedback_url})}"


def _feedback_rate_limited(request) -> bool:
    limit = settings.FEEDBACK_RATE_LIMIT_PER_HOUR
    if limit <= 0:
        return False
    client = rate_limit.client_address(request, settings.CLIENT_IP_HEADER)
    count, _ = rate_limit.hit("feedback", client, window=3600)
    if count == limit + 1:
        logger.warning("Feedback rate limit reached", extra={"limit": limit})
    return count > limit


@require_http_methods(["GET", "POST"])
def feedback_view(request):
    if not settings.FEATURE_FLAGS.get("FEEDBACK"):
        raise Http404

    feedback_settings = FeedbackSettings.for_request(request)
    entries = form_entries(feedback_settings.questions)
    if not any(entry.kind != "information" for entry in entries):
        raise Http404

    sign_in = feedback_settings.sign_in
    signed_in = request.user.is_authenticated
    inferred_referrer = _normalised_referrer(
        request.GET.get("referrer") or request.META.get("HTTP_REFERER")
    )
    sign_in_url = _feedback_sign_in_url(request, inferred_referrer)

    if not signed_in and sign_in == FeedbackSettings.SignIn.REQUIRED:
        return render(
            request,
            "feedback/form.html",
            {"form": None, "submitted": False, "sign_in_url": sign_in_url},
        )

    # Whether the feedback is from someone: never when the site takes only anonymous feedback.
    identified = signed_in and sign_in != FeedbackSettings.SignIn.ANONYMOUS
    form_kwargs = {
        "require_an_answer": feedback_settings.require_an_answer,
        "offer_anonymous": identified and sign_in == FeedbackSettings.SignIn.OPTIONAL,
    }
    status = 200
    rate_limited = False

    if request.method == "POST":
        form = FeedbackForm(entries, request.POST, **form_kwargs)
        if _feedback_rate_limited(request):
            rate_limited = True
            status = 429
        elif form.is_valid():
            if not form.is_bot():
                feedback = Feedback(
                    answers=form.answers(),
                    referrer=_normalised_referrer(form.cleaned_data["referrer"]) or inferred_referrer,
                )
                if identified and not form.cleaned_data.get("anonymous"):
                    feedback.user = request.user
                    feedback.name = _user_display_name(request.user)
                    feedback.email = (request.user.email or "").strip()
                user_agent = request.META.get("HTTP_USER_AGENT", "").strip()
                feedback.browser = _browser_from_user_agent(user_agent)
                feedback.is_mobile = _is_mobile_user_agent(user_agent)
                feedback.save()
            return redirect(f"{reverse('feedback')}?submitted=1")
    else:
        form = FeedbackForm(entries, initial={"referrer": inferred_referrer}, **form_kwargs)

    return render(
        request,
        "feedback/form.html",
        {
            "form": form,
            "submitted": request.GET.get("submitted") == "1",
            "rate_limited": rate_limited,
            "identified": identified,
            "always_anonymous": sign_in == FeedbackSettings.SignIn.ANONYMOUS,
            "sign_in_url": sign_in_url,
            "feedback_name": _user_display_name(request.user) if identified else "",
            "feedback_email": (request.user.email or "").strip() if identified else "",
        },
        status=status,
    )


def oidc_login_redirect(request):
    next_url = safe_oidc_next_url(request, request.GET.get("next"))
    if next_url is None:
        next_url = safe_oidc_next_url(
            request, request.session.get(ADMIN_OIDC_NEXT_URL_KEY)
        )

    if next_url:
        request.session[ADMIN_OIDC_NEXT_URL_KEY] = next_url
    else:
        request.session.pop(ADMIN_OIDC_NEXT_URL_KEY, None)

    return redirect(build_oidc_login_url(next_url))


def admin_login(request):
    """Stand in for Wagtail's admin sign-in page, which we do not use.

    Sign-in is SSO only, so there is no local password form. Registered under
    the ``wagtailadmin_login`` name, this catches both routes to that page: an
    unauthenticated visitor (normally already redirected to SSO by
    ``AdminOIDCLoginMiddleware``) is sent to SSO, an authenticated user with CMS
    access is sent on to the admin, and an authenticated user without CMS
    access -- who has passed SSO but is not staff -- gets the editable
    "no access" page (403) rather than a password form they cannot use.
    """
    user = request.user
    if not user.is_authenticated:
        return oidc_login_redirect(request)
    if user.has_perm("wagtailadmin.access_admin"):
        return redirect("wagtailadmin_home")
    return render(request, "403.html", status=403)


def oidc_callback(request, provider_id):
    return allauth_oidc_callback(request, provider_id)


def oidc_login(request, provider_id):
    return allauth_oidc_login(request, provider_id)


@require_http_methods(["GET", "POST"])
def account_logout_redirect(request):
    django_logout(request)
    return redirect(build_oidc_logout_url())


@require_POST
def wagtail_logout_redirect(request):
    django_logout(request)
    return redirect("/")
