import time

from django.core.management.base import BaseCommand, CommandError

from govuk import admin_jobs
from govuk.catalogue import sync_job
from govuk.features import catalogue_enabled
from govuk.models import AdminJob, CatalogueSync


class Command(BaseCommand):
    """For the schedule: runs the same job as "Sync now", so the two never overlap."""

    help = "Sync each content main page that has a repository from it."

    def add_arguments(self, parser):
        parser.add_argument(
            "--force", action="store_true", help="Sync even when the repo has not changed."
        )

    def handle(self, *args, **options):
        if not catalogue_enabled():
            self.stdout.write("The content catalogue is off (FEATURE_CATALOGUE); nothing to sync.")
            return
        rows = list(CatalogueSync.objects.select_related("main_page"))
        if not rows:
            self.stdout.write("No content main page syncs from a repository.")
            return
        failed = []
        for row in rows:
            job = sync_job.start(row.main_page, force=options["force"])
            if job.kind != sync_job.KEY:
                failed.append(f"{row.repository}: not synced while '{job.get_kind_display()}' is running")
                continue
            job = self._run(job)
            level, text = sync_job.outcome(job) if job.state == AdminJob.State.DONE else ("error", job.message)
            for warning in job.failures:
                self.stdout.write(self.style.WARNING(f"- {warning}"))
            if level == "error":
                failed.append(f"{row.repository}: {text}")
            else:
                self.stdout.write(self.style.SUCCESS(f"{row.repository}: {text}"))
        if failed:
            raise CommandError("\n".join(failed))

    @staticmethod
    def _run(job: AdminJob) -> AdminJob:
        while job.state == AdminJob.State.RUNNING:
            try:
                job = admin_jobs.step(job)
            except admin_jobs.JobBusy:
                # An admin's page is stepping it too; either may take the next step.
                time.sleep(1)
                job.refresh_from_db()
        return job
