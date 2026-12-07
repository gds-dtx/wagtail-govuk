"""Fetch every external catalogue entry's source into the content index, then embed new text.

Refused or unreachable sources are reported but do not fail the run, since a few always will.
"""

from django.core.management.base import BaseCommand, CommandError

from govuk.content_index import INDEX_OFF, embeddings
from govuk.content_index.harvest import harvest_all
from govuk.features import content_index_enabled
from govuk.models import HarvestedSource, catalogue_enabled

from .embed_content_index import report as report_embeddings


class Command(BaseCommand):
    help = "Fetch external catalogue entries' sources into the content index, then embed new text."

    def add_arguments(self, parser):
        parser.add_argument("--url", action="append", help="Fetch only this source. Repeatable.")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Fetch every page in full, not only those that say they have changed.",
        )
        parser.add_argument(
            "--no-embed",
            action="store_true",
            help="Leave new and changed text without a vector (see embed_content_index).",
        )

    def handle(self, *args, **options):
        if not content_index_enabled():
            raise CommandError(INDEX_OFF)
        if not catalogue_enabled():
            raise CommandError("The content catalogue is off (FEATURE_CATALOGUE).")
        result = harvest_all(force=options["force"], urls=options["url"])
        for line in result.lines:
            self.stdout.write(line)
        outcomes = [*HarvestedSource.Status.values, "removed", "error"]
        self.stdout.write(", ".join(f"{result.counts[outcome]} {outcome}" for outcome in outcomes) + ".")
        # Before the errors are raised, so one bad source leaves the rest with vectors.
        embedded = None
        if not options["no_embed"] and embeddings.get_embedder() is not None:
            embedded = embeddings.embed_missing()
            report_embeddings(self, embedded)
        if result.counts["error"]:
            raise CommandError(f"{result.counts['error']} sources failed unexpectedly.")
        if embedded and embedded.counts["failed"]:
            raise CommandError(f"{embedded.counts['failed']} texts could not be embedded.")
