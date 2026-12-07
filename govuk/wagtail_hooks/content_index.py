"""Content catalogue › Index: the content index's state, and its jobs. Superusers only.

The page sends a job's steps one after another (``govuk/static/govuk/js/content-index-jobs.js``);
without JavaScript, each "Run the next step" sends one.
"""

import functools

from django.contrib import messages
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.views.decorators.http import require_GET, require_POST
from wagtail import hooks
from wagtail.admin.auth import permission_denied

from govuk.features import catalogue_enabled, content_index_enabled
from govuk.models import IndexJob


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
    from govuk.content_index import jobs
    from govuk.content_index.status import index_status

    job = jobs.unfinished() or IndexJob.objects.first()
    running = job is not None and job.state == IndexJob.State.RUNNING
    return render(
        request,
        "wagtailadmin/catalogue/index.html",
        {
            "status": index_status(),
            "job": job,
            "running": running,
            "progress": jobs.progress(job) if job else None,
            # Just started here: its page sends the steps without being asked.
            "autostart": running and job.stepped_at is None,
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
    if kind not in IndexJob.Kind.values:
        return HttpResponseBadRequest("Unknown job.")
    existing = jobs.unfinished()
    if existing is not None:
        messages.warning(request, f"“{existing.get_kind_display()}” has not finished: continue or stop it first.")
    else:
        jobs.start(kind, request.user, force=bool(request.POST.get("force")))
    return redirect("govuk_content_index")


@_superusers
@require_POST
def step_view(request, job_id):
    from govuk.content_index import jobs

    job = get_object_or_404(IndexJob, pk=job_id)
    wants_json = "application/json" in request.headers.get("Accept", "")
    try:
        job = jobs.step(job)
    except jobs.JobBusy:
        if wants_json:
            return JsonResponse({**jobs.progress(job), "busy": True}, status=409)
        messages.info(request, "Another open page is running this job's next step. Try again in a moment.")
        return redirect("govuk_content_index")
    if wants_json:
        return JsonResponse(jobs.progress(job))
    return redirect("govuk_content_index")


@_superusers
@require_POST
def stop_view(request, job_id):
    from govuk.content_index import jobs

    job = get_object_or_404(IndexJob, pk=job_id)
    jobs.stop(job)
    messages.success(request, f"Stopped “{job.get_kind_display()}”. What it did so far is kept.")
    return redirect("govuk_content_index")


@hooks.register("register_admin_urls")
def register_content_index_admin_urls():
    return [
        path("catalogue/index/", index_view, name="govuk_content_index"),
        path("catalogue/index/start/", start_view, name="govuk_content_index_start"),
        path("catalogue/index/jobs/<int:job_id>/step/", step_view, name="govuk_content_index_step"),
        path("catalogue/index/jobs/<int:job_id>/stop/", stop_view, name="govuk_content_index_stop"),
    ]
