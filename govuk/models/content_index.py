"""The content index: every published, public page, role and skill as Markdown.

Holds only what a signed-out reader could already see. Read by MCP and AI search.
"""

from django.conf import settings
from django.db import models
from django.db.models import Q
from pgvector.django import VectorField


class IndexedDocument(models.Model):
    class Kind(models.TextChoices):
        PAGE = "page", "Page"
        ROLE = "role", "Role"
        SKILL = "skill", "Skill"

    class Origin(models.TextChoices):
        SITE = "site", "This site"
        EXTERNAL = "external", "Published elsewhere"

    # Exactly one source is set; CASCADE so a deleted item cannot linger here.
    page = models.OneToOneField(
        "wagtailcore.Page",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    role = models.OneToOneField(
        "govuk.GovukRole",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    skill = models.OneToOneField(
        "govuk.GovukSkill",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    origin = models.CharField(max_length=10, choices=Origin.choices, default=Origin.SITE)
    site = models.ForeignKey(
        "wagtailcore.Site",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    # No host, so a change of hostname needs no rebuild.
    url_path = models.CharField(max_length=500)
    source_url = models.URLField(max_length=500, blank=True)
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    # The search badge ("Role", "Standard"...); empty for an ordinary page.
    type_label = models.CharField(max_length=80, blank=True)
    breadcrumbs = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    markdown = models.TextField(blank=True)
    last_updated = models.DateTimeField(null=True, blank=True)
    # Unchanged items are skipped; bumping ``INDEX_VERSION`` redoes them all.
    content_hash = models.CharField(max_length=64)
    index_version = models.PositiveIntegerField(default=0)
    indexed_at = models.DateTimeField(auto_now=True)
    # Hash of the title, type and description, keying its ``ContentEmbedding``.
    embedding_hash = models.CharField(max_length=64, blank=True, db_index=True)

    class Meta:
        verbose_name = "indexed document"
        ordering = ["title", "pk"]
        indexes = [models.Index(fields=["kind", "origin"], name="govuk_indexdoc_kind_origin")]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(page__isnull=False, role__isnull=True, skill__isnull=True)
                    | Q(page__isnull=True, role__isnull=False, skill__isnull=True)
                    | Q(page__isnull=True, role__isnull=True, skill__isnull=False)
                ),
                name="govuk_indexeddocument_one_source",
            )
        ]

    def __str__(self) -> str:
        return self.title


class IndexedChunk(models.Model):
    document = models.ForeignKey(
        IndexedDocument, on_delete=models.CASCADE, related_name="chunks"
    )
    position = models.PositiveIntegerField()
    # Outermost first ("Testing › Screen readers"); empty before the first heading.
    heading_path = models.CharField(max_length=500, blank=True)
    # Only where the page gives headings stable ids (the catalogue's pages do).
    anchor = models.CharField(max_length=200, blank=True)
    # Where an external entry's section is published, when not at the entry's own source.
    url = models.URLField(max_length=500, blank=True)
    page_title = models.CharField(max_length=255, blank=True)
    text = models.TextField()
    # Set on save without calling the model; ``embed_content_index`` makes the vector.
    embedding_hash = models.CharField(max_length=64, blank=True, db_index=True)

    class Meta:
        verbose_name = "indexed chunk"
        ordering = ["document", "position"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "position"], name="govuk_indexedchunk_position"
            )
        ]

    def __str__(self) -> str:
        return f"{self.document} #{self.position}"


class HarvestedSource(models.Model):
    """An external catalogue entry's source text; a failed fetch keeps the last copy."""

    class Status(models.TextChoices):
        OK = "ok", "Fetched"
        FAILED = "failed", "Could not be fetched"
        BLOCKED = "blocked", "Refused by the source"
        NO_TEXT = "no_text", "No text found"
        SKIPPED = "skipped", "Not fetched"

    url = models.URLField(max_length=500, unique=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SKIPPED)
    reason = models.CharField(max_length=300, blank=True)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    fetched_url = models.URLField(max_length=500, blank=True)
    title = models.CharField(max_length=255, blank=True)
    # [{url, title, markdown}]: one per address (a multi-part guide has several).
    sections = models.JSONField(default=list, blank=True)
    # [{url, title}]: the pages GOV.UK puts under this one, fetched in turn.
    children = models.JSONField(default=list, blank=True)
    content_hash = models.CharField(max_length=64, blank=True)
    # The ``sources.HARVEST_VERSION`` it was read under; an older one is read again in full.
    harvest_version = models.PositiveSmallIntegerField(default=0)
    # For conditional requests.
    etag = models.CharField(max_length=200, blank=True)
    last_modified = models.CharField(max_length=100, blank=True)
    source_updated_at = models.DateTimeField(null=True, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    succeeded_at = models.DateTimeField(null=True, blank=True)
    failures = models.PositiveIntegerField(default=0, help_text="Failed attempts since the last success.")

    class Meta:
        verbose_name = "harvested source"
        ordering = ["url"]

    def __str__(self) -> str:
        return self.url

    @property
    def markdown(self) -> str:
        from govuk.content_index.sources import sections_markdown

        return sections_markdown(self.sections or [])

    @property
    def characters(self) -> int:
        return sum(len(section.get("markdown") or "") for section in self.sections or [])


class ContentEmbedding(models.Model):
    """One text's vector from one model, keyed by text hash.

    Keyed by hash, not by chunk, because chunks are remade on every change and
    unchanged text should keep its vector. No fixed length, so a new model needs
    no migration.
    """

    model = models.CharField(max_length=100)
    text_hash = models.CharField(max_length=64)
    vector = VectorField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "content embedding"
        constraints = [
            models.UniqueConstraint(fields=["model", "text_hash"], name="govuk_contentembedding_model_text")
        ]

    def __str__(self) -> str:
        return f"{self.model} {self.text_hash[:12]}"


class IndexJob(models.Model):
    """A content index job started from the admin, run in steps its page sends one after another.

    There is no task worker and a request may take 30 seconds, so each step does
    a few seconds of work and the ``cursor`` holds what is left.
    """

    class Kind(models.TextChoices):
        HARVEST = "harvest", "Harvest external sources"
        REBUILD = "rebuild", "Rebuild the index"
        EMBED = "embed", "Embed new text"

    class State(models.TextChoices):
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        STOPPED = "stopped", "Stopped"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    state = models.CharField(max_length=10, choices=State.choices, default=State.RUNNING)
    phases = models.JSONField(default=list)
    cursor = models.JSONField(default=dict)
    options = models.JSONField(default=dict, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    # The latest lines that were not "ok".
    failures = models.JSONField(default=list, blank=True)
    message = models.CharField(max_length=500, blank=True)
    done = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    started_at = models.DateTimeField(auto_now_add=True)
    stepped_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    # Held while a step runs, so two open pages never step the same job at once.
    lease_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "content index job"
        ordering = ["-started_at"]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} ({self.get_state_display()})"
