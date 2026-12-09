"""Admin jobs too long for one request, run a step at a time.

There is no task worker, and a request may take 30 seconds, so a job's page
sends one step after another (``govuk/static/govuk/js/admin-jobs.js``). Each
step does up to ``STEP_SECONDS`` of work (always some), saves what is left in
the job's ``cursor``, and returns. A job whose page was closed pauses; Continue
picks it up.

Each kind of job is a ``JobKind``, registered by the module that does the work:
``govuk.content_index.jobs``, ``govuk.catalogue.import_job``,
``govuk.catalogue.sync_job`` and ``govuk.page_import_job``.
"""

import base64
import importlib
import json
import logging
import time
import zlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from govuk.models import AdminJob

logger = logging.getLogger(__name__)

# Leaves room under the 30-second request timeout for a fetch or a batch begun just before it.
STEP_SECONDS = 15
LEASE = timedelta(seconds=45)
# No step for this long: the page that sent them was closed.
PAUSED_AFTER = timedelta(minutes=2)
MAX_FAILURES = 200

KIND_MODULES = (
    "govuk.content_index.jobs",
    "govuk.catalogue.import_job",
    "govuk.catalogue.sync_job",
    "govuk.page_import_job",
)


@dataclass
class JobKind:
    key: str
    phases: list[str]
    # phase: function(job, deadline, context) -> True once the phase has nothing left.
    run: dict[str, Callable]
    # phase: (label, units), e.g. ("Harvesting", "entries").
    labels: dict[str, tuple[str, str]]
    enabled: Callable[[], bool]
    can_run: Callable[[object, AdminJob], bool]
    home_url: Callable[[AdminJob], str]
    # phase: function(job) setting ``job.total`` and the cursor's lists.
    begin: dict[str, Callable] = field(default_factory=dict)
    finish: Callable[[AdminJob], None] | None = None
    # Flash messages, as (level, text), for the step that finishes the job.
    finished_messages: Callable[[AdminJob], list[tuple[str, str]]] = lambda job: []
    # More for the progress line, by phase.
    extra_progress: Callable[[AdminJob, str], dict] = lambda job, phase: {}


KINDS: dict[str, JobKind] = {}


def register(kind: JobKind) -> JobKind:
    KINDS[kind.key] = kind
    return kind


def kind_of(job_or_key) -> JobKind:
    key = getattr(job_or_key, "kind", job_or_key)
    if key not in KINDS:
        for module in KIND_MODULES:
            importlib.import_module(module)
    return KINDS[key]


class JobBusy(Exception):
    """Another step of the job is running."""


# -- payloads -----------------------------------------------------------------------


def pack(data) -> bytes:
    return zlib.compress(json.dumps(data).encode("utf-8"))


def unpack(job: AdminJob):
    return json.loads(zlib.decompress(bytes(job.payload)).decode("utf-8")) if job.payload else None


def pack_files(files: dict[str, bytes | None]) -> bytes:
    return pack({path: None if data is None else base64.b64encode(data).decode("ascii") for path, data in files.items()})


def unpack_files(job: AdminJob) -> dict[str, bytes | None]:
    return {path: None if data is None else base64.b64decode(data) for path, data in (unpack(job) or {}).items()}


# -- running ------------------------------------------------------------------------


def unfinished(lane: str) -> AdminJob | None:
    return AdminJob.objects.filter(lane=lane, state=AdminJob.State.RUNNING).first()


def latest(lane: str) -> AdminJob | None:
    return unfinished(lane) or AdminJob.objects.filter(lane=lane).first()


def is_paused(job: AdminJob) -> bool:
    last = job.stepped_at or job.started_at
    return job.state == AdminJob.State.RUNNING and last is not None and timezone.now() - last > PAUSED_AFTER


def start(key: str, user=None, *, lane: str, **fields) -> AdminJob:
    """A new job, or the lane's unfinished one: one at a time."""
    job = unfinished(lane)
    if job is not None:
        return job
    kind = kind_of(key)
    job = AdminJob(
        kind=key,
        lane=lane,
        phases=list(kind.phases),
        cursor={"phase": 0},
        started_by=user if getattr(user, "is_authenticated", False) else None,
        **fields,
    )
    job.save()
    _begin_phase(job, kind)
    job.save()
    return job


def stop(job: AdminJob) -> None:
    if job.state == AdminJob.State.RUNNING:
        job.state, job.finished_at, job.message, job.payload = AdminJob.State.STOPPED, timezone.now(), "Stopped.", None
        job.save(update_fields=["state", "finished_at", "message", "payload"])


def step(job: AdminJob, **context) -> AdminJob:
    """Does one step of ``job``. Raises ``JobBusy`` if another step holds it.

    ``context`` reaches each phase's function (tests pass a fetcher).
    """
    now = timezone.now()
    claimed = (
        AdminJob.objects.filter(pk=job.pk, state=AdminJob.State.RUNNING)
        .filter(Q(lease_until__isnull=True) | Q(lease_until__lt=now))
        .update(lease_until=now + LEASE)
    )
    if not claimed:
        job.refresh_from_db()
        if job.state != AdminJob.State.RUNNING:
            return job
        raise JobBusy()
    job.refresh_from_db()
    kind = kind_of(job)
    deadline = time.monotonic() + STEP_SECONDS
    try:
        phase = job.phases[job.cursor["phase"]]
        if kind.run[phase](job, deadline, context):
            job.cursor["phase"] += 1
            if job.cursor["phase"] >= len(job.phases):
                _finish(job, kind)
            else:
                _begin_phase(job, kind)
    except Exception:
        logger.exception("An admin job step failed", extra={"job": job.pk, "kind": job.kind})
        job.state, job.finished_at, job.payload = AdminJob.State.STOPPED, timezone.now(), None
        job.message = f"Stopped by an error. The site's logs have the details (job {job.pk})."
    job.stepped_at, job.lease_until = timezone.now(), None
    job.save()
    return job


def progress(job: AdminJob) -> dict:
    kind = kind_of(job)
    phase = job.phases[job.cursor["phase"]] if job.cursor.get("phase", 0) < len(job.phases) else ""
    label, units = kind.labels.get(phase, ("", ""))
    return {
        "id": job.pk,
        "kind": job.get_kind_display(),
        "state": job.state,
        "paused": is_paused(job),
        "phase": label,
        "done": job.done,
        "total": job.total,
        "units": units,
        "pages": None,
        "counts": job.counts,
        "failures": job.failures[-5:],
        "message": job.message,
        **(kind.extra_progress(job, phase) if phase else {}),
    }


def add(job: AdminJob, counts, failures=()) -> None:
    merged = Counter(job.counts)
    merged.update({key: value for key, value in dict(counts).items() if value})
    job.counts = dict(merged)
    job.failures = (job.failures + list(failures))[-MAX_FAILURES:]


def _begin_phase(job: AdminJob, kind: JobKind) -> None:
    job.done = job.total = 0
    begin = kind.begin.get(job.phases[job.cursor["phase"]])
    if begin is not None:
        begin(job)


def _finish(job: AdminJob, kind: JobKind) -> None:
    job.state, job.finished_at = AdminJob.State.DONE, timezone.now()
    if kind.finish is not None:
        kind.finish(job)
    job.payload = None
    if not job.message:
        job.message = "Finished" + (f", with {len(job.failures)} problems." if job.failures else ".")
