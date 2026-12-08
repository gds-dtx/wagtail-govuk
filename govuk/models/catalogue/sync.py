"""A content main page mirrored from a catalogue repo."""

from django.db import models


class CatalogueSync(models.Model):
    """Its repo, and what the last sync found. Not page fields, so turning it on or off is an admin action."""

    main_page = models.OneToOneField(
        "govuk.ContentMainPage", on_delete=models.CASCADE, related_name="catalogue_sync"
    )
    repository = models.CharField(max_length=200, help_text="owner/name on GitHub.")
    branch = models.CharField(max_length=100, blank=True, help_text="Blank for the default branch.")
    commit = models.CharField(max_length=40, blank=True)
    # A repo-source entry's repo, as owner/name@ref, to its commit.
    source_commits = models.JSONField(default=dict, blank=True)
    # Entry id to a hash of what it was made from.
    entry_hashes = models.JSONField(default=dict, blank=True)
    sync_version = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    warnings = models.JSONField(default=list, blank=True)
    counts = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "catalogue sync"

    def __str__(self):
        return f"{self.repository}@{self.branch or 'default'}"

    @property
    def commit_url(self) -> str:
        return f"https://github.com/{self.repository}/commit/{self.commit}" if self.commit else ""
