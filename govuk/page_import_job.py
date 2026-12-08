"""The pages import as an admin job (``govuk.admin_jobs``), a few pages a step.

The uploaded file is checked when it arrives (``check_payload``) and kept with
the job until it ends. Every per-page permission is checked as the user who
started it, as the import always has, so only they, or a superuser, step it.
Its last step flashes the messages the import always showed.
"""

import time
from dataclasses import asdict

from django.urls import reverse
from wagtail.models import Page

from govuk import admin_jobs
from govuk.admin_jobs import JobKind
from govuk.models import AdminJob

from .page_import_export import (
    PageImportResult,
    _import_page_node,
    _import_role_node,
    _import_skill_node,
    _raw_parts,
    import_home,
    import_role_references,
    import_setup,
    page_node_at,
    page_nodes,
)

KEY = AdminJob.Kind.PAGES_IMPORT


def lane(site) -> str:
    return f"pages-import:{site.pk}"


def start(payload: dict, *, site, user, result: PageImportResult) -> AdminJob:
    """A new import of ``payload`` (already checked, with ``result`` so far), or the site's unfinished one."""
    job = admin_jobs.start(KEY, user, lane=lane(site), site=site, payload=admin_jobs.pack(payload))
    if "result" not in job.cursor:
        job.cursor["result"] = asdict(result)
        job.save(update_fields=["cursor"])
    return job


def errors_preview(errors: list[str]) -> str:
    preview = "; ".join(errors[:3])
    if len(errors) > 3:
        preview = f"{preview}; and {len(errors) - 3} more."
    return preview


def result_messages(result: PageImportResult) -> list[tuple[str, str]]:
    """The import's flash messages, as (level, text)."""
    if not result.processed and result.errors:
        # Every reason, not the first: a file can be refused for several at once.
        return [("error", f"Nothing was imported. {errors_preview(result.errors)}")]
    drafted = f" {result.drafted} left as drafts for a publisher to review." if result.drafted else ""
    out = [
        (
            "success",
            "Import complete. "
            f"Processed {result.processed}, created {result.created}, "
            f"updated {result.updated}, skipped {result.skipped}.{drafted}",
        )
    ]
    if result.notes:
        # What the import did beyond what the counts show, such as replacing a placeholder home page.
        out.append(("info", " ".join(result.notes)))
    if result.errors:
        out.append(("warning", f"Some items were skipped: {errors_preview(result.errors)}"))
    return out


def result(job: AdminJob) -> PageImportResult | None:
    data = job.cursor.get("result")
    return PageImportResult(**data) if data else None


# -- phases: each returns True once it has nothing left -------------------------------


class _Step:
    """One step's view of the job: the payload, the result so far, and the user."""

    def __init__(self, job: AdminJob):
        self.job = job
        self.payload = admin_jobs.unpack(job)
        self.raw = _raw_parts(self.payload)
        self.result = result(job)
        self.user = job.started_by

    def save(self) -> None:
        self.job.cursor["result"] = asdict(self.result)


def _setup(job: AdminJob, deadline: float, context: dict) -> bool:
    step = _Step(job)
    job.cursor["tag_lookup"] = import_setup(step.payload, site=job.site, user=step.user, result=step.result)
    step.save()
    return True


def _items(job: AdminJob, deadline: float, name: str, import_one) -> bool:
    """Skills or roles, from where the last step left off."""
    step = _Step(job)
    items = step.raw[name]
    first = True
    while job.done < len(items) and (first or time.monotonic() < deadline):
        import_one(items[job.done], step)
        job.done += 1
        first = False
    step.save()
    return job.done >= len(items)


def _begin_items(name: str):
    def begin(job: AdminJob) -> None:
        job.total = len(_raw_parts(admin_jobs.unpack(job))[name])

    return begin


def _skills(job: AdminJob, deadline: float, context: dict) -> bool:
    return _items(job, deadline, "skills", lambda node, step: _import_skill_node(node=node, user=step.user, result=step.result))


def _roles(job: AdminJob, deadline: float, context: dict) -> bool:
    imported = job.cursor.setdefault("imported_roles", [])

    def import_one(node, step):
        slug = _import_role_node(node=node, user=step.user, result=step.result)
        if slug:
            imported.append(slug)

    return _items(job, deadline, "roles", import_one)


def _role_references(job: AdminJob, deadline: float, context: dict) -> bool:
    step = _Step(job)
    import_role_references(step.raw["roles"], imported_slugs=set(job.cursor.get("imported_roles", [])), result=step.result)
    step.save()
    return True


def _home(job: AdminJob, deadline: float, context: dict) -> bool:
    step = _Step(job)
    job.cursor["site_root"] = import_home(step.payload, site=job.site, user=step.user, result=step.result).pk
    step.save()
    return True


def _begin_pages(job: AdminJob) -> None:
    job.cursor["nodes"] = [list(item) for item in page_nodes(_raw_parts(admin_jobs.unpack(job))["pages"])]
    job.cursor["pages"] = {}
    job.total = len(job.cursor["nodes"])


def _pages(job: AdminJob, deadline: float, context: dict) -> bool:
    step = _Step(job)
    cursor = job.cursor
    site_root = Page.objects.get(pk=cursor["site_root"]).specific
    # The same object for a parent's children, as the import always used: Wagtail counts its children on it.
    loaded = {site_root.pk: site_root}
    pages, nodes, tag_lookup = cursor["pages"], cursor["nodes"], cursor["tag_lookup"]
    first = True
    while nodes and (first or time.monotonic() < deadline):
        path, parent = nodes.pop(0)
        job.done += 1
        parent_id = None if parent is None else pages.get(parent)
        if parent is not None and parent_id is None:
            pages[path] = None  # its parent was not imported, so neither is it
            continue
        if parent_id is not None and parent_id not in loaded:
            loaded[parent_id] = Page.objects.get(pk=parent_id).specific
        page = _import_page_node(
            node=page_node_at(step.raw["pages"], path),
            parent_page=site_root if parent is None else loaded[parent_id],
            site_root=site_root,
            user=step.user,
            result=step.result,
            tag_lookup=tag_lookup,
        )
        pages[path] = page.pk if page is not None else None
        if page is not None:
            loaded.setdefault(page.pk, page)
        first = False
    step.save()
    return not nodes


def _finish(job: AdminJob) -> None:
    summary = result(job)
    job.counts = {
        key: getattr(summary, key) for key in ("processed", "created", "updated", "skipped", "drafted") if getattr(summary, key)
    }
    job.failures = summary.errors[-admin_jobs.MAX_FAILURES :]
    job.message = result_messages(summary)[0][1][:500]


def _messages(job: AdminJob) -> list[tuple[str, str]]:
    summary = result(job)
    if job.state != AdminJob.State.DONE or summary is None:
        return []
    return result_messages(summary)


def can_run(user, job: AdminJob) -> bool:
    if not getattr(user, "is_authenticated", False) or not user.has_perm("wagtailadmin.access_admin"):
        return False
    return user.is_superuser or user.pk == job.started_by_id


def _home_url(job: AdminJob) -> str:
    return f"{reverse('govuk_pages_import_export')}?site_id={job.site_id}" if job.site_id else reverse("govuk_pages_import_export")


admin_jobs.register(
    JobKind(
        key=KEY,
        phases=["setup", "skills", "roles", "role_references", "home", "pages"],
        run={
            "setup": _setup,
            "skills": _skills,
            "roles": _roles,
            "role_references": _role_references,
            "home": _home,
            "pages": _pages,
        },
        begin={"skills": _begin_items("skills"), "roles": _begin_items("roles"), "pages": _begin_pages},
        labels={
            "setup": ("Importing the site's name, tags and wording", ""),
            "skills": ("Importing skills", "skills"),
            "roles": ("Importing roles", "roles"),
            "role_references": ("Linking roles", ""),
            "home": ("Importing the home page", ""),
            "pages": ("Importing pages", "pages"),
        },
        enabled=lambda: True,
        can_run=can_run,
        home_url=_home_url,
        finish=_finish,
        finished_messages=_messages,
    )
)
