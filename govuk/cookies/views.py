from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
)
from django.shortcuts import render
from django.views.decorators.http import require_http_methods
from wagtail.models import Site
from wagtail.views import serve

from govuk.cookies import (
    CONFIRMATION_PARAMETER,
    categories_on,
    essential_cookies,
    modules_on,
    read_policy,
    write_policy,
)
from govuk.models import CookieSettings
from govuk.views import _page_feedback_return_path


def _redirect(location: str) -> HttpResponseRedirect:
    response = HttpResponseRedirect(location)
    response.status_code = 303
    return response


@require_http_methods(["GET", "POST"])
def cookies_view(request):
    """/cookies/: the cookies in use, and the form that changes the reader's choice.

    The banner posts here too (``cookies=accept|reject`` for every category); in
    the background with JavaScript, otherwise followed by a redirect back.
    """
    site = Site.find_for_request(request)
    if site is None:
        raise Http404
    cookie_settings = CookieSettings.for_site(site)
    categories = categories_on(site)
    if not categories and not cookie_settings.show_cookies_page:
        # Turned off for the site's own cookie statement: a root page called "cookies".
        return serve(request, request.path_info.lstrip("/"))

    if request.method == "POST":
        if not categories:
            return HttpResponseBadRequest("Nothing to consent to")
        from_banner = request.POST.get("cookies") in ("accept", "reject")
        if from_banner:
            accepted = request.POST["cookies"] == "accept"
            choices = {category.key: accepted for category in categories}
        else:
            answers = {category.key: request.POST.get(f"cookies-{category.key}") for category in categories}
            if any(answer not in ("yes", "no") for answer in answers.values()):
                return HttpResponseBadRequest("Answer each question yes or no")
            choices = {key: answer == "yes" for key, answer in answers.items()}

        if request.headers.get("X-Requested-With") == "fetch":
            response = HttpResponse(status=204)
        elif from_banner:
            path = _page_feedback_return_path(request, request.POST.get("next"))
            response = _redirect(f"{path}?{CONFIRMATION_PARAMETER}={'accepted' if accepted else 'rejected'}")
        else:
            response = _redirect(f"{request.path}?{CONFIRMATION_PARAMETER}=saved")
        write_policy(response, cookie_settings.consent_version, choices)
        return response

    choices = read_policy(request, cookie_settings.consent_version) or {}
    on = modules_on(site)
    sections = [
        {
            "category": category,
            "modules": [(module, module.cookies(site)) for module in on if module.category == category],
            "allowed": choices.get(category.key, False),
        }
        for category in categories
    ]
    return render(
        request,
        "cookies/cookies_page.html",
        {
            "page_heading": cookie_settings.page_heading or "Cookies",
            "page_body": cookie_settings.page_body,
            "essential_cookies": essential_cookies(),
            "sections": sections,
            "saved": request.GET.get(CONFIRMATION_PARAMETER) == "saved",
        },
    )
