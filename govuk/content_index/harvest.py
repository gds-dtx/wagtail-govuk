"""Fetches external catalogue entries' sources into the content index.

An entry's source is a tree of pages (``tree``): each page is fetched and kept
on its own, with its own conditional request, as a Service Manual guide can
change without its topic changing. Never run on publish. A failed fetch keeps
the last text, so a brief outage does not empty the index; a page found to have
no text does.
"""

import hashlib
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone
from wagtail.models import Page

from govuk.models import ContentEntryExternalPage, HarvestedSource

from . import indexer, sources
from .extract import eligible_pages
from .fetch import FetchError, Robots
from .sources import ROBOTS_REFUSAL, NoText, NotModified, SourceSkipped, read_source
from .tree import TreePage, entry_tree, starts, stored_rows, walk

logger = logging.getLogger(__name__)

# Seconds between two requests to the same host in one run.
HOST_DELAY_SECONDS = 1.0
REFUSAL_STATUSES = {401, 403, 429, ROBOTS_REFUSAL}


@dataclass
class HarvestResult:
    counts: Counter = field(default_factory=Counter)
    lines: list[str] = field(default_factory=list)
    # Pages a deadline left for the next run.
    left: int = 0


def external_entries():
    return ContentEntryExternalPage.objects.filter(pk__in=eligible_pages().values("pk"))


def source_urls() -> list[str]:
    """Every page of every entry's source, as last fetched."""
    rows = stored_rows()
    return sorted({page.url for entry in external_entries() for page in entry_tree(entry, rows)})


def _content_hash(sections: list[dict], children: list[dict]) -> str:
    payload = json.dumps({"sections": sections, "children": children}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def harvest_source(
    url: str, *, fetcher=None, robots=None, force: bool = False, reindex: bool = True
) -> HarvestedSource:
    """Fetches one page; ``changed`` on the row says whether its entries need re-indexing."""
    source, _ = HarvestedSource.objects.get_or_create(url=url)
    previous_hash = source.content_hash
    now = timezone.now()
    source.fetched_at = now
    source.http_status = None
    # A copy read under older rules is read again, not checked.
    conditional = not force and source.harvest_version == sources.HARVEST_VERSION
    try:
        text = read_source(
            url,
            fetcher=fetcher,
            robots=robots if robots is not None else Robots(fetcher),
            etag=source.etag if conditional else "",
            last_modified=source.last_modified if conditional else "",
        )
    except NotModified:
        source.status, source.reason = HarvestedSource.Status.OK, ""
        source.succeeded_at, source.failures, source.http_status = now, 0, 304
    except FetchError as exc:
        refused = exc.status in REFUSAL_STATUSES
        source.status = HarvestedSource.Status.BLOCKED if refused else HarvestedSource.Status.FAILED
        source.reason = str(exc)[:300]
        source.http_status = exc.status if exc.status != ROBOTS_REFUSAL else None
        source.failures += 1
    except (SourceSkipped, NoText) as exc:
        source.status = (
            HarvestedSource.Status.SKIPPED if isinstance(exc, SourceSkipped) else HarvestedSource.Status.NO_TEXT
        )
        source.reason = str(exc)[:300]
        source.harvest_version = sources.HARVEST_VERSION
        source.title = source.content_hash = source.etag = source.last_modified = ""
        source.sections, source.children = [], []
        source.source_updated_at = None
        source.succeeded_at, source.failures = now, 0
    else:
        source.status, source.reason = HarvestedSource.Status.OK, ""
        source.http_status = 200
        source.harvest_version = sources.HARVEST_VERSION
        source.fetched_url = text.fetched_url[:500]
        source.title = text.title[:255]
        source.sections, source.children = text.sections, text.children
        source.content_hash = _content_hash(text.sections, text.children)
        source.etag, source.last_modified = text.etag[:200], text.last_modified[:100]
        source.source_updated_at = text.updated_at
        source.succeeded_at, source.failures = now, 0
    with transaction.atomic():
        source.save()
    # Re-index on failure too: the entries show the reason.
    source.changed = source.content_hash != previous_hash or source.status != HarvestedSource.Status.OK
    if source.changed and reindex:
        reindex_entries(entries_holding([url]))
    logger.info(
        "Harvested an external source",
        extra={"host": urlsplit(url).hostname, "status": source.status, "http_status": source.http_status},
    )
    return source


def entries_holding(urls) -> list[int]:
    urls = set(urls)
    if not urls:
        return []
    rows = stored_rows()
    return [
        entry.pk
        for entry in ContentEntryExternalPage.objects.all()
        if urls & {page.url for page in entry_tree(entry, rows)}
    ]


def reindex_entries(entry_ids) -> None:
    if entry_ids:
        indexer.index_pages(Page.objects.filter(pk__in=entry_ids))


class _Run:
    """One harvest: each page fetched once, however many entries hold it.

    Past the ``deadline`` (checked after the first fetch, so a run always gets
    somewhere) pages are read as stored. A page fetched at or after ``since``,
    by an earlier step of the same job, is not fetched again.
    """

    def __init__(self, *, fetcher=None, force=False, delay=0.0, deadline=None, since=None):
        self.fetcher, self.force, self.delay, self.deadline, self.since = fetcher, force, delay, deadline, since
        self.robots = Robots(fetcher)
        self.stored = stored_rows()
        self.fetched: dict[str, HarvestedSource | None] = {}
        self.changed: set[str] = set()
        self.result = HarvestResult()
        self.requests = 0
        self._last_request: dict[str, float] = {}

    def page(self, url: str, *, force: bool = False):
        if url in self.fetched:
            return self.fetched[url]
        stored = self.stored.get(url)
        if self.since is not None and stored is not None and stored.fetched_at and stored.fetched_at >= self.since:
            self.fetched[url] = stored
            return stored
        if self.deadline is not None and self.requests and time.monotonic() >= self.deadline:
            self.result.left += 1
            self.fetched[url] = self.stored.get(url)
            return self.fetched[url]
        host = urlsplit(url).hostname or ""
        wait = self._last_request.get(host, 0) + self.delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.requests += 1
        try:
            source = harvest_source(
                url, fetcher=self.fetcher, robots=self.robots, force=self.force or force, reindex=False
            )
        except Exception as exc:
            logger.exception("Could not harvest an external source", extra={"host": host})
            self.result.counts["error"] += 1
            self.result.lines.append(f"error    {url}: {exc}")
            source = self.stored.get(url)
        else:
            self.result.counts[source.status] += 1
            detail = f"{source.characters:,} characters" if source.sections else source.reason
            self.result.lines.append(f"{source.status:<8} {url}" + (f": {detail}" if detail else ""))
            if source.changed:
                self.changed.add(url)
        finally:
            self._last_request[host] = time.monotonic()
        self.fetched[url] = source
        return source

    def tree(self, start_pages, *, force_starts: bool = False) -> list[TreePage]:
        forced = {url for url, _ in start_pages} if force_starts else set()
        return walk(start_pages, lambda url: self.page(url, force=url in forced))

    def entry(self, entry, *, force_starts: bool = False) -> list[TreePage]:
        pages = self.tree(starts(entry), force_starts=force_starts)
        if self.changed & {page.url for page in pages}:
            reindex_entries([entry.pk])
        return pages


def harvest_entry(entry, *, fetcher=None, deadline: float | None = None) -> tuple[list[TreePage], HarvestResult]:
    """Fetch now: the entry's address and listed parts in full, the pages under them if changed."""
    run = _Run(fetcher=fetcher, deadline=deadline)
    return run.entry(entry, force_starts=True), run.result


def harvest_all(*, fetcher=None, force: bool = False, urls=None, delay: float | None = None) -> HarvestResult:
    """Every entry's source; or only ``urls``, an entry's address meaning its whole source."""
    run = _Run(fetcher=fetcher, force=force, delay=HOST_DELAY_SECONDS if delay is None else delay)
    entries = list(external_entries())
    if urls is None:
        for entry in entries:
            run.entry(entry)
        removed, _ = HarvestedSource.objects.exclude(url__in=source_urls()).delete()
        run.result.counts["removed"] += removed
        return run.result
    by_address = {entry.source_url: entry for entry in entries}
    for url in urls:
        if url in by_address:
            run.entry(by_address[url])
        else:
            pages = run.tree([(url, None)])
            reindex_entries(entries_holding(run.changed & {page.url for page in pages}))
    return run.result
