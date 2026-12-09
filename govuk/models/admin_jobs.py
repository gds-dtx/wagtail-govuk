"""Long admin jobs, run in steps their page sends one after another (``govuk.admin_jobs``)."""

from django.conf import settings
from django.db import models


class AdminJob(models.Model):
    """A job started from the admin, too long for one request.

    There is no task worker and a request may take 30 seconds, so each step does
    a few seconds of work and the ``cursor`` holds what is left.
    """

    class Kind(models.TextChoices):
        HARVEST = "harvest", "Harvest external sources"
        REBUILD = "rebuild", "Rebuild the index"
        EMBED = "embed", "Embed new text"
        CATALOGUE_IMPORT = "catalogue_import", "Import a catalogue"
        CATALOGUE_SYNC = "catalogue_sync", "Sync a catalogue"
        CATALOGUE_UNSYNC = "catalogue_unsync", "Stop syncing a catalogue"
        PAGES_IMPORT = "pages_import", "Import pages"

    class State(models.TextChoices):
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        STOPPED = "stopped", "Stopped"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    # One unfinished job per lane: the content index's, or one import per main page or site.
    lane = models.CharField(max_length=100, db_index=True)
    state = models.CharField(max_length=10, choices=State.choices, default=State.RUNNING)
    phases = models.JSONField(default=list)
    cursor = models.JSONField(default=dict)
    options = models.JSONField(default=dict, blank=True)
    # The job's input (an uploaded file, a downloaded catalogue), compressed; cleared when it ends.
    payload = models.BinaryField(null=True, blank=True)
    target_page = models.ForeignKey(
        "wagtailcore.Page", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    site = models.ForeignKey("wagtailcore.Site", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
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
        verbose_name = "admin job"
        ordering = ["-started_at"]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} ({self.get_state_display()})"
