"""The catalogue import as an admin job (``govuk.admin_jobs``), a few entries a step.

The files are read once, when it starts (an upload, or GitHub's download), and
kept with the job until it ends. Who may run it is the import's own rule:
permission to publish the main page; only its starter, or a superuser, steps it.
"""

import time
from dataclasses import asdict

from django.urls import reverse

from govuk import admin_jobs
from govuk.admin_jobs import JobKind
from govuk.features import catalogue_enabled
from govuk.models import AdminJob

from .catalogue import read_catalogue
from .import_catalogue import ImportResult, _Importer
from .repository import RepositoryRef

KEY = AdminJob.Kind.CATALOGUE_IMPORT


def lane(main_page) -> str:
    return f"catalogue-import:{main_page.pk}"


def start(main_page, files, *, repository=None, publish=True, update_existing=False, user=None) -> AdminJob:
    """A new import, or the main page's unfinished one."""
    return admin_jobs.start(
        KEY,
        user,
        lane=lane(main_page),
        target_page=main_page,
        payload=admin_jobs.pack_files(files),
        options={
            "publish": publish,
            "update_existing": update_existing,
            "repository": asdict(repository) if repository else None,
        },
    )


def result(job: AdminJob) -> ImportResult | None:
    """What the import did, as its summary shows it."""
    state = job.cursor.get("importer")
    if not state:
        return None
    return ImportResult(**{**state["result"], "warnings": list(state["result"]["warnings"])})


def _importer(job: AdminJob, files, context: dict) -> _Importer:
    repository = job.options.get("repository")
    importer = _Importer(
        job.target_page.specific,
        files,
        repository=RepositoryRef(**repository) if repository else None,
        fetch=context.get("fetch"),
        publish=job.options.get("publish", True),
        update_existing=job.options.get("update_existing", False),
        user=job.started_by,
    )
    state = job.cursor.get("importer")
    return importer.restore(state) if state else importer


def _setup(job: AdminJob, deadline: float, context: dict) -> bool:
    files = admin_jobs.unpack_files(job)
    catalogue = read_catalogue(files)
    importer = _importer(job, files, context)
    importer.begin(catalogue)
    job.cursor["entries"] = [record.id for record in catalogue.entries]
    job.cursor["importer"] = importer.state()
    return True


def _begin_entries(job: AdminJob) -> None:
    job.total = len(job.cursor["entries"])


def _entries(job: AdminJob, deadline: float, context: dict) -> bool:
    files = admin_jobs.unpack_files(job)
    records = {record.id: record for record in read_catalogue(files).entries}
    importer = _importer(job, files, context)
    entries = job.cursor["entries"]
    first = True
    while entries and (first or time.monotonic() < deadline):
        record = records.get(entries.pop(0))
        if record is not None:
            importer.import_entry(record)
        first = False
    job.done = job.total - len(entries)
    job.cursor["importer"] = importer.state()
    return not entries


def _related(job: AdminJob, deadline: float, context: dict) -> bool:
    importer = _importer(job, admin_jobs.unpack_files(job), context)
    importer.finish()
    job.cursor["importer"] = importer.state()
    return True


def _finish(job: AdminJob) -> None:
    summary = result(job)
    job.counts = {"created": summary.created, "updated": summary.updated, "skipped": summary.skipped}
    job.failures = summary.warnings[-admin_jobs.MAX_FAILURES :]
    job.message = summary.summary()[:500]


def _messages(job: AdminJob) -> list[tuple[str, str]]:
    summary = result(job)
    if job.state != AdminJob.State.DONE or summary is None:
        return []
    return [("warning" if summary.warnings else "success", f"Imported. {summary.summary()}")]


def can_run(user, job: AdminJob) -> bool:
    page = job.target_page
    if page is None or not getattr(user, "is_authenticated", False):
        return False
    if not (user.is_superuser or user.pk == job.started_by_id):
        return False
    return page.permissions_for_user(user).can_publish()


admin_jobs.register(
    JobKind(
        key=KEY,
        phases=["setup", "entries", "related"],
        run={"setup": _setup, "entries": _entries, "related": _related},
        begin={"entries": _begin_entries},
        labels={
            "setup": ("Importing the vocabularies and groups", ""),
            "entries": ("Importing", "entries"),
            "related": ("Linking related entries", ""),
        },
        enabled=catalogue_enabled,
        can_run=can_run,
        home_url=lambda job: reverse("govuk_catalogue_import", args=[job.target_page_id]),
        finish=_finish,
        finished_messages=_messages,
    )
)
