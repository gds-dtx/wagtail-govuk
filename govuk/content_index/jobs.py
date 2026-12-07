"""The content index's admin jobs: harvest, rebuild and embed (``govuk.admin_jobs``).

Superusers only, from Content catalogue › Index; one at a time, in the ``index`` lane.
"""

import time

from django.urls import reverse
from wagtail.models import Page

from govuk import admin_jobs
from govuk.admin_jobs import JobKind, add
from govuk.features import catalogue_enabled, content_index_enabled
from govuk.models import (
    AdminJob,
    ContentEntryExternalPage,
    GovukRole,
    GovukSkill,
    HarvestedSource,
)

from . import embeddings, harvest, indexer
from .extract import IndexContext
from .tree import starts

LANE = "index"
REBUILD_BATCH = 10
LABELS = {
    "harvest": ("Harvesting", "entries"),
    "rebuild": ("Rebuilding", "pages, roles and skills"),
    "embed": ("Embedding", "texts"),
}


def unfinished() -> AdminJob | None:
    return admin_jobs.unfinished(LANE)


def start(kind: str, user=None, *, force: bool = False) -> AdminJob:
    return admin_jobs.start(kind, user, lane=LANE, options={"force": bool(force)})


# -- phases: each returns True once it has nothing left -------------------------------


def _begin_harvest(job: AdminJob) -> None:
    job.cursor["entries"] = list(harvest.external_entries().order_by("path").values_list("pk", flat=True))
    job.cursor["changed"] = []
    job.total = len(job.cursor["entries"])


def _begin_rebuild(job: AdminJob) -> None:
    job.cursor["pages"] = list(Page.objects.filter(depth__gt=1).order_by("path").values_list("pk", flat=True))
    job.cursor["roles"] = list(GovukRole.objects.order_by("pk").values_list("pk", flat=True))
    job.cursor["skills"] = list(GovukSkill.objects.order_by("pk").values_list("pk", flat=True))
    job.total = sum(len(job.cursor[name]) for name in ("pages", "roles", "skills"))


def _begin_embed(job: AdminJob) -> None:
    embedder = embeddings.get_embedder()
    job.total = 0 if embedder is None else embeddings.embed_missing(embedder=embedder, dry_run=True).counts["embedded"]


def _harvest(job: AdminJob, deadline: float, context: dict) -> bool:
    cursor = job.cursor
    run = harvest._Run(
        fetcher=context.get("fetcher"),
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
    add(job, run.result.counts, (line for line in run.result.lines if not line.startswith("ok ")))
    if cursor["entries"]:
        return False
    removed, _ = HarvestedSource.objects.exclude(url__in=harvest.source_urls()).delete()
    add(job, {"removed": removed})
    return True


def _rebuild(job: AdminJob, deadline: float, context: dict) -> bool:
    cursor, force = job.cursor, job.options.get("force", False)
    ctx, result = IndexContext(), indexer.IndexResult()

    def pages(ids):
        indexer.index_pages(Page.objects.filter(pk__in=ids), ctx=ctx, force=force, result=result)

    def roles(ids):
        indexer.index_roles(GovukRole.objects.filter(pk__in=ids), ctx=ctx, force=force, result=result)

    def skills(ids):
        indexer.index_skills(GovukSkill.objects.filter(pk__in=ids), ctx=ctx, force=force, result=result)

    work = (("pages", pages), ("roles", roles), ("skills", skills))
    first = True
    for name, index in work:
        while cursor[name] and (first or time.monotonic() < deadline):
            batch, cursor[name] = cursor[name][:REBUILD_BATCH], cursor[name][REBUILD_BATCH:]
            index(batch)
            job.done += len(batch)
            first = False
    add(job, result.counts, result.failures)
    return not any(cursor[name] for name, _ in work)


def _embed(job: AdminJob, deadline: float, context: dict) -> bool:
    embedder = embeddings.get_embedder()
    if embedder is None:
        job.message = "Embeddings are off (CONTENT_INDEX_EMBEDDINGS), so nothing was embedded."
        return True
    result = embeddings.embed_missing(embedder=embedder, deadline=deadline)
    add(job, {key: result.counts[key] for key in ("embedded", "removed", "failed")}, result.failures)
    job.done = min(job.total, job.done + result.counts["embedded"] + result.counts["failed"])
    return not result.counts["left"]


def _pages_fetched(job: AdminJob, phase: str) -> dict:
    # An entry can have hundreds of pages, so count those too.
    if phase != "harvest":
        return {}
    return {"pages": sum(job.counts.get(key, 0) for key in (*HarvestedSource.Status.values, "error"))}


def _enabled() -> bool:
    return catalogue_enabled() and content_index_enabled()


def _superuser(user, job) -> bool:
    return bool(getattr(user, "is_superuser", False))


for _key, _phases in (
    (AdminJob.Kind.HARVEST, ["harvest", "embed"]),
    (AdminJob.Kind.REBUILD, ["rebuild", "embed"]),
    (AdminJob.Kind.EMBED, ["embed"]),
):
    admin_jobs.register(
        JobKind(
            key=_key,
            phases=_phases,
            run={"harvest": _harvest, "rebuild": _rebuild, "embed": _embed},
            begin={"harvest": _begin_harvest, "rebuild": _begin_rebuild, "embed": _begin_embed},
            labels=LABELS,
            enabled=_enabled,
            can_run=_superuser,
            home_url=lambda job: reverse("govuk_content_index"),
            extra_progress=_pages_fetched,
        )
    )
