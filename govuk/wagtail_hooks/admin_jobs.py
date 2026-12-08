"""Stepping and stopping admin jobs (``govuk.admin_jobs``), whatever their kind.

Each kind says who may run it and where its page is; the step that finishes a
job adds that kind's flash messages, which its page shows when it reloads.
"""

import functools

from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import path
from django.views.decorators.http import require_POST
from wagtail import hooks
from wagtail.admin.auth import permission_denied

from govuk import admin_jobs
from govuk.models import AdminJob


def _job_view(view):
    @functools.wraps(view)
    def wrapped(request, job_id):
        job = get_object_or_404(AdminJob, pk=job_id)
        kind = admin_jobs.kind_of(job)
        if not kind.enabled():
            raise Http404
        if not kind.can_run(request.user, job):
            return permission_denied(request)
        return view(request, job, kind)

    return require_POST(wrapped)


def job_context(request, job) -> dict:
    """For ``wagtailadmin/jobs/progress.html``: ``job`` is the lane's latest, or None."""
    running = job is not None and job.state == AdminJob.State.RUNNING
    return {
        "job": job,
        "running": running,
        "progress": admin_jobs.progress(job) if job else None,
        # Just started by whoever is looking: its page sends the steps without being asked.
        "autostart": running and job.stepped_at is None and job.started_by_id == request.user.pk,
    }


def _flash(request, job, kind) -> None:
    for level, text in kind.finished_messages(job):
        messages.add_message(request, getattr(messages, level.upper()), text)


@_job_view
def step_view(request, job, kind):
    wants_json = "application/json" in request.headers.get("Accept", "")
    was_running = job.state == AdminJob.State.RUNNING
    try:
        job = admin_jobs.step(job)
    except admin_jobs.JobBusy:
        if wants_json:
            return JsonResponse({**admin_jobs.progress(job), "busy": True}, status=409)
        messages.info(request, "Another open page is running this job's next step. Try again in a moment.")
        return redirect(kind.home_url(job))
    if was_running and job.state != AdminJob.State.RUNNING:
        _flash(request, job, kind)
    if wants_json:
        return JsonResponse(admin_jobs.progress(job))
    return redirect(kind.home_url(job))


@_job_view
def stop_view(request, job, kind):
    admin_jobs.stop(job)
    messages.success(request, f"Stopped “{job.get_kind_display()}”. What it did so far is kept.")
    return redirect(kind.home_url(job))


@hooks.register("register_admin_urls")
def register_admin_job_urls():
    return [
        path("jobs/<int:job_id>/step/", step_view, name="govuk_admin_job_step"),
        path("jobs/<int:job_id>/stop/", stop_view, name="govuk_admin_job_stop"),
    ]
