"""Content catalogue › Index: the content index's state, and its jobs. Superusers only.

Jobs are stepped and stopped by ``admin_jobs``' views.
"""

import functools

from django.contrib import messages
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import path
from django.views.decorators.http import require_GET, require_POST
from wagtail import hooks
from wagtail.admin.auth import permission_denied

from govuk.features import catalogue_enabled, content_index_enabled
from govuk.models import AdminJob

INDEX_KINDS = (AdminJob.Kind.HARVEST, AdminJob.Kind.REBUILD, AdminJob.Kind.EMBED)


def _superusers(view):
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        if not (catalogue_enabled() and content_index_enabled()):
            raise Http404
        if not request.user.is_superuser:
            return permission_denied(request)
        return view(request, *args, **kwargs)

    return wrapped


@_superusers
@require_GET
def index_view(request):
    from govuk import admin_jobs
    from govuk.content_index import jobs
    from govuk.content_index.status import index_status

    from .admin_jobs import job_context

    job = admin_jobs.latest(jobs.LANE)
    return render(
        request,
        "wagtailadmin/catalogue/index.html",
        {
            "status": index_status(),
            **job_context(request, job),
            "header_title": "Content index",
            "page_title": "Content index",
            "header_icon": "search",
        },
    )


@_superusers
@require_POST
def start_view(request):
    from govuk.content_index import jobs

    kind = request.POST.get("kind", "")
    if kind not in INDEX_KINDS:
        return HttpResponseBadRequest("Unknown job.")
    existing = jobs.unfinished()
    if existing is not None:
        messages.warning(request, f"“{existing.get_kind_display()}” has not finished: continue or stop it first.")
    else:
        jobs.start(kind, request.user, force=bool(request.POST.get("force")))
    return redirect("govuk_content_index")


@hooks.register("register_admin_urls")
def register_content_index_admin_urls():
    return [
        path("catalogue/index/", index_view, name="govuk_content_index"),
        path("catalogue/index/start/", start_view, name="govuk_content_index_start"),
    ]
