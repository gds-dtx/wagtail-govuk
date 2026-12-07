"""Content index jobs run from the admin, a step at a time.

There is no task worker, and a request may take 30 seconds, so the Index page
sends one step after another. Each step does up to ``STEP_SECONDS`` of work
(always some), saves what is left in the job's ``cursor``, and returns. A job
whose page was closed pauses; any superuser can continue it.
"""

import logging
import time
from collections import Counter
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone
from wagtail.models import Page

from govuk.models import (
    ContentEntryExternalPage,
    GovukRole,
    GovukSkill,
    HarvestedSource,
    IndexJob,
)

from . import embeddings, harvest, indexer
from .extract import IndexContext
from .tree import starts

logger = logging.getLogger(__name__)

# Leaves room under the 30-second request timeout for a fetch or a batch begun just before it.
STEP_SECONDS = 15
LEASE = timedelta(seconds=45)
# No step for this long: the page that sent them was closed.
PAUSED_AFTER = timedelta(minutes=2)
REBUILD_BATCH = 10
MAX_FAILURES = 200

PHASES = {
    IndexJob.Kind.HARVEST: ["harvest", "embed"],
    IndexJob.Kind.REBUILD: ["rebuild", "embed"],
    IndexJob.Kind.EMBED: ["embed"],
}
PHASE_LABELS = {"harvest": "Harvesting", "rebuild": "Rebuilding", "embed": "Embedding"}
PHASE_UNITS = {"harvest": "entries", "rebuild": "pages, roles and skills", "embed": "texts"}


class JobBusy(Exception):
    """Another step of the job is running."""


def unfinished() -> IndexJob | None:
    return IndexJob.objects.filter(state=IndexJob.State.RUNNING).first()


def is_paused(job: IndexJob) -> bool:
    last = job.stepped_at or job.started_at
    return job.state == IndexJob.State.RUNNING and last is not None and timezone.now() - last > PAUSED_AFTER


def start(kind: str, user=None, *, force: bool = False) -> IndexJob:
    """A new job, or the unfinished one: one at a time."""
    job = unfinished()
    if job is not None:
        return job
    job = IndexJob.objects.create(
        kind=kind,
        phases=PHASES[kind],
        cursor={"phase": 0},
        options={"force": bool(force)},
        started_by=user if getattr(user, "is_authenticated", False) else None,
    )
    _begin_phase(job)
    job.save()
    return job


def stop(job: IndexJob) -> None:
    if job.state == IndexJob.State.RUNNING:
        job.state, job.finished_at, job.message = IndexJob.State.STOPPED, timezone.now(), "Stopped."
        job.save(update_fields=["state", "finished_at", "message"])


def step(job: IndexJob, *, fetcher=None) -> IndexJob:
    """Does one step of ``job``. Raises ``JobBusy`` if another step holds it."""
    now = timezone.now()
    claimed = (
        IndexJob.objects.filter(pk=job.pk, state=IndexJob.State.RUNNING)
        .filter(Q(lease_until__isnull=True) | Q(lease_until__lt=now))
        .update(lease_until=now + LEASE)
    )
    if not claimed:
        job.refresh_from_db()
        if job.state != IndexJob.State.RUNNING:
            return job
        raise JobBusy()
    job.refresh_from_db()
    deadline = time.monotonic() + STEP_SECONDS
    try:
        phase = job.phases[job.cursor["phase"]]
        finished = {"harvest": _harvest, "rebuild": _rebuild, "embed": _embed}[phase](job, deadline, fetcher)
        if finished:
            job.cursor["phase"] += 1
            if job.cursor["phase"] >= len(job.phases):
                _finish(job)
            else:
                _begin_phase(job)
    except Exception as exc:
        logger.exception("A content index job step failed", extra={"job": job.pk, "kind": job.kind})
        job.state, job.finished_at = IndexJob.State.STOPPED, timezone.now()
        job.message = f"Stopped by an error: {exc}"[:500]
    job.stepped_at, job.lease_until = timezone.now(), None
    job.save()
    return job


def progress(job: IndexJob) -> dict:
    phase = job.phases[job.cursor["phase"]] if job.cursor.get("phase", 0) < len(job.phases) else ""
    return {
        "id": job.pk,
        "kind": job.get_kind_display(),
        "state": job.state,
        "paused": is_paused(job),
        "phase": PHASE_LABELS.get(phase, ""),
        "done": job.done,
        "total": job.total,
        "units": PHASE_UNITS.get(phase, ""),
        # An entry can have hundreds of pages, so count those too.
        "pages": sum(job.counts.get(key, 0) for key in (*HarvestedSource.Status.values, "error")) if phase == "harvest" else None,
        "counts": job.counts,
        "failures": job.failures[-5:],
        "message": job.message,
    }


# -- phases: each returns True once it has nothing left -------------------------------


def _begin_phase(job: IndexJob) -> None:
    phase = job.phases[job.cursor["phase"]]
    job.done = 0
    if phase == "harvest":
        job.cursor["entries"] = list(harvest.external_entries().order_by("path").values_list("pk", flat=True))
        job.cursor["changed"] = []
        job.total = len(job.cursor["entries"])
    elif phase == "rebuild":
        job.cursor["pages"] = list(Page.objects.filter(depth__gt=1).order_by("path").values_list("pk", flat=True))
        job.cursor["roles"] = list(GovukRole.objects.order_by("pk").values_list("pk", flat=True))
        job.cursor["skills"] = list(GovukSkill.objects.order_by("pk").values_list("pk", flat=True))
        job.total = sum(len(job.cursor[name]) for name in ("pages", "roles", "skills"))
    elif phase == "embed":
        embedder = embeddings.get_embedder()
        job.total = 0 if embedder is None else embeddings.embed_missing(embedder=embedder, dry_run=True).counts["embedded"]


def _add(job: IndexJob, counts, failures=()) -> None:
    merged = Counter(job.counts)
    merged.update({key: value for key, value in dict(counts).items() if value})
    job.counts = dict(merged)
    job.failures = (job.failures + list(failures))[-MAX_FAILURES:]


def _harvest(job: IndexJob, deadline: float, fetcher) -> bool:
    cursor = job.cursor
    run = harvest._Run(
        fetcher=fetcher,
        force=job.options.get("force", False),
        delay=harvest.HOST_DELAY_SECONDS,
        deadline=deadline,
        since=job.started_at,
    )
    run.changed = set(cursor["changed"])
    while cursor["entries"]:
        entry = ContentEntryExternalPage.objects.filter(pk=cursor["entries"][0]).first()
        if entry is not None:
            pages = run.tree(starts(entry))
            if run.result.left:
                break  # cut short: this entry again next step
            if run.changed & {page.url for page in pages}:
                harvest.reindex_entries([entry.pk])
        cursor["entries"].pop(0)
        job.done = job.total - len(cursor["entries"])
        if time.monotonic() >= deadline:
            break
    cursor["changed"] = sorted(run.changed)
    _add(job, run.result.counts, (line for line in run.result.lines if not line.startswith("ok ")))
    if cursor["entries"]:
        return False
    removed, _ = HarvestedSource.objects.exclude(url__in=harvest.source_urls()).delete()
    _add(job, {"removed": removed})
    return True


def _rebuild(job: IndexJob, deadline: float, fetcher) -> bool:
    cursor, force = job.cursor, job.options.get("force", False)
    ctx, result = IndexContext(), indexer.IndexResult()
    work = (
        ("pages", lambda ids: indexer.index_pages(Page.objects.filter(pk__in=ids), ctx=ctx, force=force, result=result)),
        ("roles", lambda ids: indexer.index_roles(GovukRole.objects.filter(pk__in=ids), ctx=ctx, force=force, result=result)),
        ("skills", lambda ids: indexer.index_skills(GovukSkill.objects.filter(pk__in=ids), ctx=ctx, force=force, result=result)),
    )
    first = True
    for name, index in work:
        while cursor[name] and (first or time.monotonic() < deadline):
            batch, cursor[name] = cursor[name][:REBUILD_BATCH], cursor[name][REBUILD_BATCH:]
            index(batch)
            job.done += len(batch)
            first = False
    _add(job, result.counts, result.failures)
    return not any(cursor[name] for name, _ in work)


def _embed(job: IndexJob, deadline: float, fetcher) -> bool:
    embedder = embeddings.get_embedder()
    if embedder is None:
        job.message = "Embeddings are off (CONTENT_INDEX_EMBEDDINGS), so nothing was embedded."
        return True
    result = embeddings.embed_missing(embedder=embedder, deadline=deadline)
    _add(job, {key: result.counts[key] for key in ("embedded", "removed", "failed")}, result.failures)
    job.done = min(job.total, job.done + result.counts["embedded"] + result.counts["failed"])
    return not result.counts["left"]


def _finish(job: IndexJob) -> None:
    job.state, job.finished_at = IndexJob.State.DONE, timezone.now()
    if not job.message:
        job.message = "Finished" + (f", with {len(job.failures)} problems." if job.failures else ".")
