"""The catalogue sync as an admin job (``govuk.admin_jobs``): "Sync now", and the scheduled command's.

Shares the import's lane, so an import and a sync of one main page never run at once.
"""

import time

from django.urls import reverse

from govuk import admin_jobs
from govuk.admin_jobs import JobKind
from govuk.features import catalogue_enabled
from govuk.models import AdminJob, CatalogueSync

from . import sync
from .bundle import GuidanceSyncError
from .catalogue import read_catalogue
from .import_job import can_run, lane

KEY = AdminJob.Kind.CATALOGUE_SYNC
STOP_KEY = AdminJob.Kind.CATALOGUE_UNSYNC


def start(main_page, *, force: bool = False, user=None) -> AdminJob:
    """A new sync, or the lane's unfinished job (perhaps an import: check its kind)."""
    return admin_jobs.start(
        KEY, user, lane=lane(main_page), target_page=main_page, options={"force": force}
    )


def _sync_row(job: AdminJob) -> CatalogueSync:
    return CatalogueSync.objects.select_related("main_page").get(main_page_id=job.target_page_id)


def _github(context: dict):
    return context.get("github") or sync.GitHub()


def _syncer(job: AdminJob, row, files, context: dict):
    # No user: an editor's own permissions on synced pages are read-only.
    syncer = sync.syncer_for(row, files, commit=job.cursor["commit"], github=_github(context))
    state = job.cursor.get("syncer")
    return syncer.restore(state) if state else syncer


def _guarded(run):
    """A sync that cannot go on is recorded on its row; later phases then do nothing."""

    def phase(job: AdminJob, deadline: float, context: dict) -> bool:
        if job.cursor.get("failed") or job.cursor.get("up_to_date"):
            return True
        row = _sync_row(job)
        try:
            return run(job, row, deadline, context)
        except GuidanceSyncError as exc:
            sync.record_failure(row, str(exc))
            job.cursor["failed"] = str(exc)
            return True
        except Exception:
            sync.record_failure(row, f"Stopped by an error. The site's logs have the details (job {job.pk}).")
            raise

    return phase


@_guarded
def _check(job, row, deadline, context) -> bool:
    sync.check_can_sync(row.main_page)
    current, commit = sync.up_to_date(row, _github(context))
    if current and not job.options.get("force"):
        sync.record_up_to_date(row, commit)
        job.cursor["up_to_date"] = commit
    return True


@_guarded
def _setup(job, row, deadline, context) -> bool:
    commit, files = _github(context)(sync.catalogue_ref(row))
    job.cursor["commit"] = commit
    job.payload = admin_jobs.pack_files(files)
    catalogue = read_catalogue(files, include_drafts=True)
    syncer = _syncer(job, row, files, context)
    syncer.begin(catalogue)
    job.cursor["entries"] = [record.id for record in catalogue.entries]
    job.cursor["syncer"] = syncer.state()
    return True


def _begin_entries(job: AdminJob) -> None:
    job.total = len(job.cursor.get("entries", []))


@_guarded
def _entries(job, row, deadline, context) -> bool:
    files = admin_jobs.unpack_files(job)
    records = {record.id: record for record in read_catalogue(files, include_drafts=True).entries}
    syncer = _syncer(job, row, files, context)
    entries = job.cursor["entries"]
    first = True
    while entries and (first or time.monotonic() < deadline):
        record = records.get(entries.pop(0))
        if record is not None:
            syncer.import_entry(record)
        first = False
    job.done = job.total - len(entries)
    job.cursor["syncer"] = syncer.state()
    return not entries


@_guarded
def _finish_sync(job, row, deadline, context) -> bool:
    syncer = _syncer(job, row, admin_jobs.unpack_files(job), context)
    syncer.finish()
    job.cursor["summary"] = sync.record_success(row, syncer, job.cursor["commit"]).summary()
    job.cursor["syncer"] = syncer.state()
    return True


def outcome(job: AdminJob) -> tuple[str, str]:
    """``(level, text)`` for a finished sync."""
    if job.cursor.get("failed"):
        return "error", f"The sync failed: {job.cursor['failed']}"
    if job.cursor.get("up_to_date"):
        return "success", f"Already up to date at {job.cursor['up_to_date'][:7]}."
    warnings = (job.cursor.get("syncer") or {}).get("result", {}).get("warnings", [])
    return ("warning" if warnings else "success"), job.cursor.get("summary", "Synced.")


def _finish(job: AdminJob) -> None:
    state = job.cursor.get("syncer") or {}
    result = state.get("result", {})
    job.counts = {
        key: result[key] for key in ("created", "updated", "skipped", "deleted") if result.get(key)
    }
    job.failures = result.get("warnings", [])[-admin_jobs.MAX_FAILURES :]
    job.message = outcome(job)[1][:500]


def _messages(job: AdminJob) -> list[tuple[str, str]]:
    return [outcome(job)] if job.state == AdminJob.State.DONE else []


def home_url(job: AdminJob) -> str:
    return reverse("govuk_catalogue_sync", args=[job.target_page_id])


admin_jobs.register(
    JobKind(
        key=KEY,
        phases=["check", "setup", "entries", "finish"],
        run={"check": _check, "setup": _setup, "entries": _entries, "finish": _finish_sync},
        begin={"entries": _begin_entries},
        labels={
            "check": ("Checking the repo for changes", ""),
            "setup": ("Syncing the vocabularies and groups", ""),
            "entries": ("Syncing", "entries"),
            "finish": ("Linking related entries and removing what the repo no longer has", ""),
        },
        enabled=catalogue_enabled,
        can_run=can_run,
        home_url=home_url,
        finish=_finish,
        finished_messages=_messages,
    )
)


# -- stop syncing: delete what the sync made, then the sync ------------------------


def start_stop(main_page, *, user=None) -> AdminJob:
    return admin_jobs.start(STOP_KEY, user, lane=lane(main_page), target_page=main_page)


def synced_pages(main_page):
    from wagtail.models import Page

    from govuk.models import ContentGroupPage, entry_page_models

    return Page.objects.child_of(main_page).type(ContentGroupPage, *entry_page_models())


def _begin_delete(job: AdminJob) -> None:
    job.total = synced_pages(job.target_page).count()


def _delete(job: AdminJob, deadline: float, context: dict) -> bool:
    from wagtail.models import Page

    first = True
    while first or time.monotonic() < deadline:
        page = synced_pages(job.target_page).first()
        if page is None:
            # Its vocabularies stay, and unlock with it.
            CatalogueSync.objects.filter(main_page_id=job.target_page_id).delete()
            return True
        admin_jobs.add(job, {"deleted": Page.objects.descendant_of(page, inclusive=True).count()})
        page.delete()
        job.done += 1
        first = False
    return False


def _stop_messages(job: AdminJob) -> list[tuple[str, str]]:
    if job.state != AdminJob.State.DONE:
        return []
    return [("success", f"Stopped syncing. {job.counts.get('deleted', 0)} pages deleted.")]


admin_jobs.register(
    JobKind(
        key=STOP_KEY,
        phases=["delete"],
        run={"delete": _delete},
        begin={"delete": _begin_delete},
        labels={"delete": ("Deleting", "groups and entries")},
        enabled=catalogue_enabled,
        can_run=can_run,
        home_url=home_url,
        finished_messages=_stop_messages,
    )
)
