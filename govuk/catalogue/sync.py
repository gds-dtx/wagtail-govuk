"""Mirror a catalogue repo into its main page's tree: what the repo has, and nothing else.

Built on the import. Entries are matched by id, groups by key, an entry's own pages
by the file they came from (so a moved file moves its page). What the repo no
longer has is deleted; an entry that cannot be read keeps its last synced pages.
An entry whose inputs are unchanged since the last sync is left alone.
"""

import hashlib
import json
import posixpath
from dataclasses import asdict, dataclass

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.utils import timezone
from django.utils.text import slugify

from .bundle import GuidanceSyncError
from .catalogue import read_catalogue
from .fetch import resolve_commit
from .import_catalogue import ImportResult, _Importer, fetch_repository
from .render import RENDER_VERSION
from .repository import RepositoryRef

# Bump when a change alters what a sync stores, so unchanged entries are synced again.
SYNC_VERSION = 1
TREE_FIELDS = ["path", "depth", "numchild", "url_path"]


def version() -> int:
    return SYNC_VERSION * 1000 + RENDER_VERSION


class GitHub:
    """Tests pass a fake with the same two calls."""

    def resolve(self, repository: RepositoryRef) -> str:
        return resolve_commit(repository)

    def __call__(self, repository: RepositoryRef):
        return fetch_repository(repository)


def catalogue_ref(sync) -> RepositoryRef:
    try:
        return RepositoryRef.parse(sync.repository, branch=sync.branch)
    except ValueError as exc:
        raise GuidanceSyncError(str(exc)) from exc


def _source_ref(record) -> RepositoryRef:
    source = record.source
    try:
        return RepositoryRef.parse(
            source["path"],
            branch=source.get("branch", ""),
            subdirectory=source.get("directory", ""),
            pin=source.get("ref", ""),
        )
    except ValueError as exc:
        raise GuidanceSyncError(str(exc)) from exc


def _commit_key(ref: RepositoryRef) -> str:
    return f"{ref.owner}/{ref.name}@{ref.pin or ref.branch}"


def _ref_from_key(key: str) -> RepositoryRef:
    repository, _, ref = key.partition("@")
    return RepositoryRef.parse(repository, pin=ref)


def up_to_date(sync, github) -> tuple[bool, str]:
    """Whether nothing has changed since the last sync that worked, and the catalogue's commit now."""
    commit = github.resolve(catalogue_ref(sync))
    if sync.error or sync.counts.get("kept") or sync.sync_version != version() or sync.commit != commit:
        return False, commit
    for key, old in sync.source_commits.items():
        try:
            if github.resolve(_ref_from_key(key)) != old:
                return False, commit
        except (GuidanceSyncError, ValueError):
            return False, commit
    return True, commit


def check_can_sync(main_page) -> None:
    from govuk.models import ContentMainPage

    if ContentMainPage.objects.exclude(pk=main_page.pk).exists():
        raise GuidanceSyncError("There is more than one content main page; delete the others to sync.")


class _Syncer(_Importer):
    def __init__(self, main_page, files, *, repository, github, hashes, user=None):
        super().__init__(
            main_page,
            files,
            repository=repository,
            fetch=self._fetch,
            publish=True,
            update_existing=True,
            user=user,
        )
        self.github = github
        self.hashes = dict(hashes)
        self.new_hashes: dict[str, str] = {}
        self.source_commits: dict[str, str] = {}
        # Entry ids synced as they were: those that could not be read, or whose sync failed.
        self.kept: set[str] = set()
        self.draft_ids: set[str] = set()
        self.entry_ids: list[str] = []
        self.vocab_keys: dict[str, list[str]] = {}
        self._by_source: dict[str, object] = {}
        self._order: dict[int, list[int]] = {}

    def _fetch(self, repository):
        commit, files = self.github(repository)
        self.source_commits[_commit_key(repository)] = commit
        return commit, files

    # -- vocabularies and groups -----------------------------------------------------

    def vocabularies(self, vocab: dict):
        from govuk.models import GovukTag

        super().vocabularies(vocab)
        for key, value in vocab.get("tags", {}).items():
            label = value.get("label") or key
            try:
                with transaction.atomic():
                    GovukTag.objects.filter(slug=key).exclude(name=label).update(name=label)
            except IntegrityError:
                self.result.warnings.append(f"tag '{key}': another tag is called '{label}'; not relabelled")

    def groups(self, vocab: dict) -> dict:
        from govuk.models import ContentGroupPage

        wanted = vocab.get("groups", {})
        for page in ContentGroupPage.objects.child_of(self.main_page).exclude(slug__in=list(wanted)):
            self._delete(page)
        pages = {}
        for key, group in wanted.items():
            title, description = group.get("label") or key, group.get("description") or ""
            page = self._existing(ContentGroupPage, self.main_page, key)
            if page is None:
                self._refresh(self.main_page)
                page = self._add_child(
                    self.main_page, ContentGroupPage(title=title, slug=key, description=description)
                )
                self._save(page)
            elif (page.title, page.description) != (title, description) or not page.live:
                page.title, page.description = title, description
                self._save(page, updated=True)
            pages[key] = page
        return pages

    # -- entries -----------------------------------------------------------------------

    def _digest(self, record) -> str:
        data = asdict(record)
        # Its place in the file list, and its related entries (linked at the end), are not its content.
        data.pop("position")
        data.pop("related")
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode())
        source_type = record.source.get("type")
        if source_type == "hosted":
            directory = record.source["path"].strip("/") + "/"
            for path in sorted(p for p in self.files if p.startswith(directory)):
                digest.update(path.encode() + b"\0" + (self.files[path] or b"") + b"\0")
        elif source_type == "repo":
            digest.update(self.source_commits.get(_commit_key(_source_ref(record)), "").encode())
        return digest.hexdigest()

    def _entry_page(self, model, entry_id):
        """The entry's page, or None; one of another entry type (its layout changed) is deleted."""
        from wagtail.models import Page

        from govuk.models import entry_page_models

        found = Page.objects.child_of(self.main_page).filter(slug=entry_id).first()
        if found is None:
            return None
        found = found.specific
        if isinstance(found, model):
            return found
        if isinstance(found, entry_page_models()):
            self._delete(found)
            return None
        raise GuidanceSyncError(
            f"'{self.main_page.title}' has a {found._meta.verbose_name} at '{entry_id}'; "
            "rename it for the entry to sync"
        )

    def entry(self, record, group_pages: dict):
        from wagtail.models import Page

        from govuk.models.catalogue.pages import ContentEntrySubPage

        if record.status == "draft":
            self.draft_ids.add(record.id)
        if record.id in self.kept:
            # Still a related entry's target.
            self.entry_pages[record.id] = (
                Page.objects.child_of(self.main_page).filter(slug=record.id).values_list("pk", flat=True).first()
            )
            return
        self._refresh(self.main_page)
        model = self._entry_model(record)
        page = self._entry_page(model, record.id)
        digest = self._digest(record)
        self.entry_pages[record.id] = page.pk if page is not None else None
        self.related[record.id] = record.related
        if page is not None and self.hashes.get(record.id) == digest:
            self.new_hashes[record.id] = digest
            self.result.skipped += 1
            return

        self._by_source = {}
        if page is not None:
            for sub_page in Page.objects.descendant_of(page).specific():
                if isinstance(sub_page, ContentEntrySubPage):
                    self._by_source[sub_page.source_path] = sub_page
        self._order = {}
        self.publish = record.status != "draft"
        try:
            super().entry(record, group_pages)
        finally:
            self.publish = True
        for left_over in self._by_source.values():
            self._delete(left_over)
        self._by_source = {}
        self._reorder()
        if record.status == "draft":
            entry_page = Page.objects.get(pk=self.entry_pages[record.id])
            for live in Page.objects.descendant_of(entry_page, inclusive=True).live().order_by("-depth"):
                live.specific.unpublish()
        self.new_hashes[record.id] = digest

    def import_entry(self, record) -> None:
        if record.id in self.kept:
            self.entry(record, {})
            return
        super().import_entry(record)
        if record.id not in self.entry_pages:
            # Its sync failed and was rolled back: its pages stay as they were.
            self.kept.add(record.id)

    def _pages(self, entry, layout, site, documents) -> dict:
        # Pages whose file is gone go first, so a new page can have their slug.
        files = {document.source_path for document in documents.values()}
        for source_path in [path for path in self._by_source if path not in files]:
            self._delete(self._by_source.pop(source_path))
        return super()._pages(entry, layout, site, documents)

    def _sub_page(self, model, parent, document):
        from wagtail.models import Page

        self._refresh(parent)
        page = self._by_source.pop(document.source_path, None)
        if page is not None:
            page = type(page).objects.filter(pk=page.pk).first()
        if page is not None and not isinstance(page, model):
            self._delete(page)
            page = None
        if page is not None and page.get_parent().pk != parent.pk:
            if Page.objects.child_of(parent).filter(slug=page.slug).exists():
                self._delete(page)
                page = None
            else:
                page.move(parent, pos="last-child")
                page = type(page).objects.get(pk=page.pk)
        if page is None:
            page = self._add_child(
                parent,
                model(title=document.title, slug=self._free_slug(parent, document), source_path=document.source_path),
            )
            page._created_now = True
        else:
            page._created_now = False
        self.slugs.setdefault(parent.pk, set()).add(page.slug)
        self._order.setdefault(parent.pk, []).append(page.pk)
        return page

    def _free_slug(self, parent, document) -> str:
        from wagtail.models import Page

        taken = self.slugs.setdefault(parent.pk, set())
        taken |= set(Page.objects.child_of(parent).values_list("slug", flat=True))
        base = slugify(posixpath.basename(document.path)) or "page"
        slug, number = base, 2
        while slug in taken:
            slug, number = f"{base}-{number}", number + 1
        return slug

    def _reorder(self) -> None:
        """Each parent's pages into the order the repo gives them."""
        from wagtail.models import Page

        for parent_pk, wanted in self._order.items():
            self._order_children(Page.objects.get(pk=parent_pk), wanted)
        self._order = {}

    @staticmethod
    def _order_children(parent, wanted: list[int]) -> None:
        from wagtail.models import Page

        children = list(Page.objects.child_of(parent).values_list("pk", flat=True))
        if [pk for pk in children if pk in set(wanted)] == wanted:
            return
        for pk in wanted:
            Page.objects.get(pk=pk).move(Page.objects.get(pk=parent.pk), pos="last-child")

    # -- saving and deleting -----------------------------------------------------------

    @staticmethod
    def _refresh(page) -> None:
        # A move elsewhere in the tree leaves an object's tree fields stale, and a save would write them back.
        page.refresh_from_db(fields=TREE_FIELDS)

    def _save(self, page, *, updated: bool = False):
        self._refresh(page)
        super()._save(page, updated=updated)

    def _delete(self, page) -> None:
        from wagtail.models import Page

        self.result.deleted += Page.objects.descendant_of(page, inclusive=True).count()
        page.delete()

    # -- the steps -----------------------------------------------------------------------

    def begin(self, catalogue) -> None:
        self.kept |= catalogue.unreadable
        self.entry_ids = [record.id for record in catalogue.entries]
        self.vocab_keys = {
            name: list(catalogue.vocabularies[name])
            for name in ("types", "scope", "professions", "groups")
        }
        for record in catalogue.entries:
            if record.source.get("type") != "repo":
                continue
            try:
                ref = _source_ref(record)
                key = _commit_key(ref)
                if key not in self.source_commits:
                    self.source_commits[key] = self.github.resolve(ref)
            except GuidanceSyncError as exc:
                self.result.warnings.append(f"{record.id}: {exc}; kept as last synced")
                self.kept.add(record.id)
        super().begin(catalogue)

    def related_entries(self):
        from wagtail.models import Page

        for entry_id, related in self.related.items():
            pk = self.entry_pages.get(entry_id)
            if not pk:
                continue
            targets = [self.entry_pages[r] for r in related if self.entry_pages.get(r)]
            missing = [r for r in related if not self.entry_pages.get(r)]
            if missing:
                self.result.warnings.append(
                    f"{entry_id}: related {', '.join(missing)} not in the catalogue; left out"
                )
            page = Page.objects.get(pk=pk).specific
            if entry_id in self.draft_ids:
                page = page.get_latest_revision_as_object()
            current = [block.value.pk for block in page.related_entries or [] if block.value is not None]
            if current == targets:
                continue
            page.related_entries = [{"type": "entry", "value": target} for target in targets]
            self._refresh(page)
            revision = page.save_revision(user=self.user, clean=False)
            if entry_id not in self.draft_ids:
                revision.publish(user=self.user)

    def finish(self) -> None:
        with transaction.atomic():
            self.related_entries()
            self._prune_entries()
            self._prune_vocabularies()
            self._order_main_page()

    def _prune_entries(self) -> None:
        from wagtail.models import Page

        from govuk.models import entry_page_models

        keep = set(self.entry_ids) | self.kept
        for page in Page.objects.child_of(self.main_page).type(*entry_page_models()).exclude(slug__in=keep):
            self._delete(page)

    def _prune_vocabularies(self) -> None:
        from govuk.models import CatalogueProfession, CatalogueScope, CatalogueType

        for model, name in ((CatalogueType, "types"), (CatalogueScope, "scope"), (CatalogueProfession, "professions")):
            for row in model.objects.exclude(key__in=self.vocab_keys.get(name, [])):
                try:
                    with transaction.atomic():
                        row.delete()
                except ProtectedError:
                    self.result.warnings.append(
                        f"{name} '{row.key}' is not in the repo but a kept entry uses it; left in place"
                    )

    def _order_main_page(self) -> None:
        """Groups, then entries, in the repo's order; the main page's own pages stay first."""
        from wagtail.models import Page

        self._refresh(self.main_page)
        by_slug = dict(Page.objects.child_of(self.main_page).values_list("slug", "pk"))
        wanted = [by_slug[slug] for slug in [*self.vocab_keys.get("groups", []), *self.entry_ids] if slug in by_slug]
        self._order_children(self.main_page, wanted)

    def state(self) -> dict:
        return {
            **super().state(),
            "hashes": self.hashes,
            "new_hashes": self.new_hashes,
            "source_commits": self.source_commits,
            "kept": sorted(self.kept),
            "draft_ids": sorted(self.draft_ids),
            "entry_ids": self.entry_ids,
            "vocab_keys": self.vocab_keys,
        }

    def restore(self, state: dict) -> "_Syncer":
        super().restore(state)
        self.hashes = dict(state["hashes"])
        self.new_hashes = dict(state["new_hashes"])
        self.source_commits = dict(state["source_commits"])
        self.kept = set(state["kept"])
        self.draft_ids = set(state["draft_ids"])
        self.entry_ids = list(state["entry_ids"])
        self.vocab_keys = {key: list(value) for key, value in state["vocab_keys"].items()}
        return self


@dataclass
class SyncResult:
    commit: str
    up_to_date: bool
    result: ImportResult
    kept: int = 0

    def summary(self) -> str:
        if self.up_to_date:
            return f"Already up to date at {self.commit[:7]}."
        text = f"Synced {self.commit[:7]}. {self.result.summary()}"
        return text + (f" {self.kept} entries kept as last synced." if self.kept else "")


def syncer_for(sync, files, *, commit: str, github, user=None) -> _Syncer:
    hashes = sync.entry_hashes if sync.sync_version == version() else {}
    return _Syncer(
        sync.main_page.specific,
        files,
        repository=catalogue_ref(sync).at(commit),
        github=github,
        hashes=hashes,
        user=user,
    )


def record_success(sync, syncer: _Syncer, commit: str) -> SyncResult:
    now = timezone.now()
    result = syncer.result
    sync.commit = commit
    sync.source_commits = syncer.source_commits
    sync.entry_hashes = syncer.new_hashes
    sync.sync_version = version()
    sync.last_attempt_at = sync.last_success_at = now
    sync.error = ""
    sync.warnings = result.warnings
    sync.counts = {
        "created": result.created,
        "updated": result.updated,
        "unchanged": result.skipped,
        "deleted": result.deleted,
        "kept": len(syncer.kept),
    }
    sync.save()
    return SyncResult(commit=commit, up_to_date=False, result=result, kept=len(syncer.kept))


def record_up_to_date(sync, commit: str) -> SyncResult:
    sync.last_attempt_at = sync.last_success_at = timezone.now()
    sync.save(update_fields=["last_attempt_at", "last_success_at"])
    return SyncResult(commit=commit, up_to_date=True, result=ImportResult())


def record_failure(sync, message: str) -> None:
    sync.last_attempt_at = timezone.now()
    sync.error = message
    sync.save(update_fields=["last_attempt_at", "error"])


def sync_catalogue(main_page, *, github=None, force: bool = False, user=None) -> SyncResult:
    """The whole sync in one go; the admin job does the same in steps."""
    from govuk.models import CatalogueSync

    sync = CatalogueSync.objects.get(main_page=main_page)
    github = github or GitHub()
    try:
        check_can_sync(main_page)
        current, commit = up_to_date(sync, github)
        if current and not force:
            return record_up_to_date(sync, commit)
        commit, files = github(catalogue_ref(sync))
        catalogue = read_catalogue(files, include_drafts=True)
        syncer = syncer_for(sync, files, commit=commit, github=github, user=user)
        syncer.begin(catalogue)
        for record in catalogue.entries:
            syncer.import_entry(record)
        syncer.finish()
    except GuidanceSyncError as exc:
        record_failure(sync, str(exc))
        raise
    return record_success(sync, syncer, commit)
