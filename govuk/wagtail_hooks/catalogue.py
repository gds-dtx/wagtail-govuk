"""Admin views for catalogue import/export, repository sync and fetching an external entry's source.

Each needs publish permission on its page (an export includes unpublished entries).
"""

import time

from django import forms
from django.contrib import messages
from django.http import Http404, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from wagtail import hooks
from wagtail.admin.auth import permission_denied

from govuk.catalogue.bundle import GuidanceSyncError
from govuk.catalogue.export_catalogue import export_catalogue
from govuk.catalogue.import_catalogue import (
    MAX_ZIP_BYTES,
    files_from_github,
    files_from_zip,
)
from govuk.features import catalogue_enabled, content_index_enabled
from govuk.models import (
    CatalogueSync,
    ContentEntryExternalPage,
    ContentMainPage,
    HarvestedSource,
)

# Fetch now answers within a request; the timer fetches what it leaves.
FETCH_NOW_SECONDS = 20


class CatalogueImportForm(forms.Form):
    zip_file = forms.FileField(
        required=False,
        label="A zipped catalogue",
        help_text="A zip of the catalogue's folder, such as GitHub's Download ZIP.",
    )
    repository = forms.CharField(
        required=False,
        label="Or a GitHub repository",
        help_text="As owner/name, such as alphagov/tech-catalogue. It must be public.",
    )
    branch = forms.CharField(required=False, help_text="Optional. The default is main.")
    update = forms.BooleanField(
        required=False,
        label="Rewrite pages the catalogue already has",
        help_text="Replaces what editors have changed on them since they were imported.",
    )
    draft = forms.BooleanField(
        required=False,
        label="Save as drafts",
        help_text="To review and publish here, rather than publish straight away.",
    )

    def clean(self):
        data = super().clean()
        if bool(data.get("zip_file")) == bool((data.get("repository") or "").strip()):
            raise forms.ValidationError("Choose a zip file or enter a repository, not both.")
        upload = data.get("zip_file")
        if upload and upload.size > MAX_ZIP_BYTES:
            raise forms.ValidationError(f"The zip file must be under {MAX_ZIP_BYTES // 1_000_000} MB.")
        return data


class CatalogueSyncForm(forms.Form):
    repository = forms.CharField(label="GitHub repository", help_text="As owner/name, such as alphagov/tech-catalogue.")
    branch = forms.CharField(required=False, help_text="Optional. The default is main.")

    def clean(self):
        from govuk.catalogue.repository import RepositoryRef

        data = super().clean()
        try:
            data["ref"] = RepositoryRef.parse(
                (data.get("repository") or "").strip(), branch=(data.get("branch") or "").strip()
            )
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return data


def _start_problem(page) -> str:
    """Why sync cannot be switched on for ``page``, or ""."""
    from govuk import admin_jobs
    from govuk.catalogue import import_job, sync_job

    if ContentMainPage.objects.exclude(pk=page.pk).exists():
        return "There is more than one content main page. Delete the others first."
    if sync_job.synced_pages(page).exists():
        return (
            "This page already has groups or entries. A synced catalogue holds only what its repo has, "
            "so delete them first."
        )
    if admin_jobs.unfinished(import_job.lane(page)) is not None:
        return "An import into this page has not finished: continue or stop it first."
    return ""


def catalogue_sync_view(request, page_id):
    """Start syncing, or the sync's status, "Sync now" and its job."""
    from govuk import admin_jobs
    from govuk.catalogue import import_job, sync, sync_job

    from .admin_jobs import job_context

    page, denied = _main_page_for(request, page_id)
    if denied:
        return denied
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    row = CatalogueSync.objects.filter(main_page=page).first()
    form = None
    if row is None:
        form = CatalogueSyncForm(request.POST if request.method == "POST" else None)
    problem = "" if row else _start_problem(page)

    if request.method == "POST":
        if admin_jobs.unfinished(import_job.lane(page)) is not None:
            messages.warning(request, "A job on this catalogue has not finished: continue or stop it first.")
            return redirect("govuk_catalogue_sync", page.pk)
        if row is not None:
            # "Sync now" always runs in full.
            sync_job.start(page, force=True, user=request.user)
            return redirect("govuk_catalogue_sync", page.pk)
        if not problem and form.is_valid():
            ref = form.cleaned_data["ref"]
            try:
                sync.GitHub().resolve(ref)
            except GuidanceSyncError as exc:
                form.add_error(None, str(exc))
            else:
                CatalogueSync.objects.create(main_page=page, repository=f"{ref.owner}/{ref.name}", branch=ref.branch)
                sync_job.start(page, user=request.user)
                return redirect("govuk_catalogue_sync", page.pk)

    job = admin_jobs.latest(import_job.lane(page))
    return render(
        request,
        "wagtailadmin/catalogue/sync.html",
        {
            "page": page,
            "sync": row,
            "form": form,
            "problem": problem,
            **job_context(request, job),
            "stop_url": reverse("govuk_catalogue_sync_stop", args=[page.pk]),
            "edit_url": reverse("wagtailadmin_pages:edit", args=[page.pk]),
            "explore_url": reverse("wagtailadmin_explore", args=[page.pk]),
            "header_title": f"Sync {page.title} from a repository",
            "page_title": "Sync from a repository",
            "header_icon": "rotate",
        },
    )


def catalogue_sync_stop_view(request, page_id):
    """A confirmation, then a job deleting what the sync made."""
    from wagtail.models import Page

    from govuk import admin_jobs
    from govuk.catalogue import import_job, sync_job

    page, denied = _main_page_for(request, page_id)
    if denied:
        return denied
    row = get_object_or_404(CatalogueSync, main_page=page)
    if request.method == "POST":
        if admin_jobs.unfinished(import_job.lane(page)) is not None:
            messages.warning(request, "A job on this catalogue has not finished: continue or stop it first.")
        else:
            sync_job.start_stop(page, user=request.user)
        return redirect("govuk_catalogue_sync", page.pk)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    from govuk.models import ContentGroupPage

    synced = sync_job.synced_pages(page)
    return render(
        request,
        "wagtailadmin/catalogue/sync_stop.html",
        {
            "page": page,
            "sync": row,
            "group_count": synced.type(ContentGroupPage).count(),
            "entry_count": synced.not_type(ContentGroupPage).count(),
            "page_count": sum(Page.objects.descendant_of(p, inclusive=True).count() for p in synced),
            "sync_url": reverse("govuk_catalogue_sync", args=[page.pk]),
            "header_title": f"Stop syncing {page.title}",
            "page_title": "Stop syncing",
            "header_icon": "warning",
        },
    )


def _main_page_for(request, page_id):
    """The main page, if the catalogue is on and the user may publish it."""
    if not catalogue_enabled():
        raise Http404
    page = get_object_or_404(ContentMainPage, pk=page_id)
    if not page.permissions_for_user(request.user).can_publish():
        return page, permission_denied(request)
    return page, None


def catalogue_import_view(request, page_id):
    """The import form, then the import's job: the files are read here, the entries in its steps."""
    from govuk import admin_jobs
    from govuk.catalogue import import_job
    from govuk.catalogue.catalogue import read_catalogue

    from .admin_jobs import job_context

    page, denied = _main_page_for(request, page_id)
    if denied:
        return denied
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    if CatalogueSync.objects.filter(main_page=page).exists():
        messages.warning(request, "This catalogue syncs from its repository, so it is not imported.")
        return redirect("govuk_catalogue_sync", page.pk)

    error = ""
    form = (
        CatalogueImportForm(request.POST, request.FILES)
        if request.method == "POST"
        else CatalogueImportForm()
    )
    if request.method == "POST" and form.is_valid():
        existing = admin_jobs.unfinished(import_job.lane(page))
        if existing is not None:
            messages.warning(request, "An import into this page has not finished: continue or stop it first.")
            return redirect("govuk_catalogue_import", page.pk)
        data = form.cleaned_data
        try:
            if data["zip_file"]:
                files, repository = files_from_zip(data["zip_file"].read()), None
            else:
                files, repository = files_from_github(
                    data["repository"].strip(), branch=data["branch"].strip()
                )
            # A catalogue that cannot be read is an error here, before any job.
            read_catalogue(files)
        except GuidanceSyncError as exc:
            error = str(exc)
        else:
            import_job.start(
                page,
                files,
                repository=repository,
                publish=not data["draft"],
                update_existing=data["update"],
                user=request.user,
            )
            return redirect("govuk_catalogue_import", page.pk)

    job = admin_jobs.latest(import_job.lane(page))
    context = job_context(request, job)
    return render(
        request,
        "wagtailadmin/catalogue/import.html",
        {
            "page": page,
            "form": form,
            **context,
            "result": import_job.result(job) if job and not context["running"] else None,
            "error": error,
            "edit_url": reverse("wagtailadmin_pages:edit", args=[page.pk]),
            "explore_url": reverse("wagtailadmin_explore", args=[page.pk]),
            "header_title": f"Import a catalogue into {page.title}",
            "page_title": "Import a catalogue",
            "header_icon": "upload",
        },
    )


def catalogue_export_view(request, page_id):
    page, denied = _main_page_for(request, page_id)
    if denied:
        return denied
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    result = export_catalogue(page)
    response = HttpResponse(result.zip_bytes(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{page.slug}-catalogue.zip"'
    return response


def catalogue_fetch_source_view(request, page_id):
    if not (catalogue_enabled() and content_index_enabled()):
        raise Http404
    page = get_object_or_404(ContentEntryExternalPage, pk=page_id)
    if not page.permissions_for_user(request.user).can_publish():
        return permission_denied(request)
    if not page.source_url:
        raise Http404
    edit_url = reverse("wagtailadmin_pages:edit", args=[page.pk])
    if request.method == "POST":
        from govuk.content_index.harvest import harvest_entry

        tree, result = harvest_entry(page, deadline=time.monotonic() + FETCH_NOW_SECONDS)
        rows = HarvestedSource.objects.in_bulk([item.url for item in tree], field_name="url")
        source = rows.get(page.source_url)
        characters = sum(row.characters for row in rows.values())
        not_fetched = result.counts["failed"] + result.counts["blocked"] + result.counts["error"]
        notes = []
        if len(tree) > 1:
            notes.append(f"{len(tree)} pages")
        if not_fetched:
            notes.append(f"{not_fetched} could not be fetched")
        if result.left:
            notes.append(f"{result.left} left for the next scheduled fetch")
        detail = f" ({', '.join(notes)})" if notes else ""
        if source is not None and source.status == HarvestedSource.Status.OK:
            messages.success(request, f"Fetched {page.source_url}: {characters:,} characters{detail}.")
        elif source is not None and source.sections:
            messages.warning(request, f"{source.reason} The text fetched before is kept.")
        else:
            messages.error(request, (source.reason if source else "") or "The page could not be fetched.")
        return redirect(edit_url)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    return render(
        request,
        "wagtailadmin/catalogue/fetch_source.html",
        {
            "page": page,
            "edit_url": edit_url,
            "header_title": f"Fetch the source of {page.title}",
            "page_title": "Fetch the source",
            "header_icon": "download",
        },
    )


@hooks.register("register_admin_urls")
def register_catalogue_admin_urls():
    return [
        path(
            "catalogue/<int:page_id>/import/",
            catalogue_import_view,
            name="govuk_catalogue_import",
        ),
        path(
            "catalogue/<int:page_id>/export/",
            catalogue_export_view,
            name="govuk_catalogue_export",
        ),
        path(
            "catalogue/<int:page_id>/sync/",
            catalogue_sync_view,
            name="govuk_catalogue_sync",
        ),
        path(
            "catalogue/<int:page_id>/sync/stop/",
            catalogue_sync_stop_view,
            name="govuk_catalogue_sync_stop",
        ),
        path(
            "catalogue/<int:page_id>/fetch-source/",
            catalogue_fetch_source_view,
            name="govuk_catalogue_fetch_source",
        ),
    ]
