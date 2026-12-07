"""Content catalogue › Index: the content index's state, and jobs run a step at a time."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from wagtail.models import Site

from govuk.content_index import embeddings, indexer, jobs
from govuk.content_index.embeddings import FakeEmbedder
from govuk.content_index.status import index_status
from govuk.models import (
    ContentEmbedding,
    ContentEntryExternalPage,
    HarvestedSource,
    IndexedChunk,
    IndexedDocument,
    IndexJob,
)
from govuk.tests.catalogue_helpers import import_fixture, make_content_main_page
from govuk.tests.test_content_index import (
    API,
    BACKUP_TEXT,
    DOC_ONE,
    DOC_TWO,
    FLAGS,
    KEYS_TEXT,
    OTHER_API,
    FakeWeb,
    api_response,
    api_url,
    document,
    guide,
    patched_web,
    publication,
)


def site_web(extra=None) -> FakeWeb:
    return FakeWeb(
        {
            API: api_response(publication()),
            api_url(DOC_ONE): api_response(document("First document", KEYS_TEXT), url=api_url(DOC_ONE)),
            api_url(DOC_TWO): api_response(document("Second document", BACKUP_TEXT), url=api_url(DOC_TWO)),
            OTHER_API: api_response(guide(), url=OTHER_API),
            **(extra or {}),
        }
    )


def run_to_the_end(job, web, *, limit=50) -> tuple[IndexJob, int]:
    steps = 0
    while job.state == IndexJob.State.RUNNING:
        job = jobs.step(job, fetcher=web)
        steps += 1
        if steps > limit:
            raise AssertionError("The job never finished.")
    return job, steps


@override_settings(FEATURE_FLAGS=FLAGS, CONTENT_INDEX_EMBEDDINGS="fake")
class IndexJobTests(TestCase):
    def setUp(self):
        self.main = make_content_main_page(Site.objects.get(is_default_site=True).root_page)
        import_fixture(self.main)
        self.entry = ContentEntryExternalPage.objects.get(slug="external-policy")
        indexer.rebuild()
        self.fake = FakeEmbedder()
        for patcher in (mock.patch.object(embeddings, "_fake", self.fake), mock.patch.object(jobs.harvest, "HOST_DELAY_SECONDS", 0)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_harvest_runs_over_several_steps_and_fetches_each_page_once(self):
        web = site_web()
        with mock.patch.object(jobs, "STEP_SECONDS", 0):
            job, steps = run_to_the_end(jobs.start(IndexJob.Kind.HARVEST), web)
        self.assertGreater(steps, 3)
        fetched = [url for url, _ in web.requests if "/api/" in url]
        self.assertEqual(len(fetched), len(set(fetched)))
        self.assertIn(api_url(DOC_TWO), fetched)
        self.assertEqual(job.state, IndexJob.State.DONE)
        self.assertGreaterEqual(job.counts["ok"], 4)
        self.assertTrue(IndexedChunk.objects.filter(document__page_id=self.entry.pk, url=DOC_TWO).exists())
        # Its embedding phase gave the new text vectors.
        self.assertEqual(index_status()["embeddings"]["waiting"], 0)
        self.assertGreater(job.counts["embedded"], 0)

    def test_a_harvest_drops_pages_no_longer_under_any_source(self):
        HarvestedSource.objects.create(url="https://gone.example/")
        job, _ = run_to_the_end(jobs.start(IndexJob.Kind.HARVEST), site_web())
        self.assertFalse(HarvestedSource.objects.filter(url="https://gone.example/").exists())
        self.assertEqual(job.counts["removed"], 1)

    def test_a_rebuild_rewrites_out_of_date_documents_then_embeds(self):
        IndexedDocument.objects.filter(page_id=self.entry.pk).update(index_version=0)
        self.assertEqual(index_status()["documents"]["stale"], 1)
        with mock.patch.object(jobs, "STEP_SECONDS", 0):
            job, steps = run_to_the_end(jobs.start(IndexJob.Kind.REBUILD), FakeWeb())
        self.assertGreater(steps, 2)
        self.assertEqual(index_status()["documents"]["stale"], 0)
        self.assertEqual(job.counts["updated"], 1)
        self.assertTrue(ContentEmbedding.objects.exists())

    def test_embedding_alone_and_with_embeddings_off(self):
        self.assertGreater(index_status()["embeddings"]["waiting"], 0)
        run_to_the_end(jobs.start(IndexJob.Kind.EMBED), FakeWeb())
        self.assertEqual(index_status()["embeddings"]["waiting"], 0)
        with override_settings(CONTENT_INDEX_EMBEDDINGS=""):
            job, steps = run_to_the_end(jobs.start(IndexJob.Kind.EMBED), FakeWeb())
        self.assertEqual((job.state, steps), (IndexJob.State.DONE, 1))
        self.assertIn("Embeddings are off", job.message)

    def test_one_job_at_a_time_and_one_step_at_a_time(self):
        job = jobs.start(IndexJob.Kind.EMBED)
        self.assertEqual(jobs.start(IndexJob.Kind.REBUILD).pk, job.pk)
        IndexJob.objects.filter(pk=job.pk).update(lease_until=timezone.now() + timedelta(seconds=30))
        with self.assertRaises(jobs.JobBusy):
            jobs.step(job)
        IndexJob.objects.filter(pk=job.pk).update(lease_until=None)
        jobs.stop(job)
        self.assertEqual(jobs.step(job).state, IndexJob.State.STOPPED)
        self.assertNotEqual(jobs.start(IndexJob.Kind.REBUILD).pk, job.pk)

    def test_a_job_with_no_step_for_a_while_is_paused(self):
        job = jobs.start(IndexJob.Kind.EMBED)
        self.assertFalse(jobs.is_paused(job))
        job.stepped_at = timezone.now() - timedelta(minutes=5)
        self.assertTrue(jobs.is_paused(job))

    def test_a_step_that_fails_stops_the_job_and_says_why(self):
        job = jobs.start(IndexJob.Kind.REBUILD)
        with mock.patch.object(jobs, "_rebuild", side_effect=RuntimeError("the database went away")):
            job = jobs.step(job)
        self.assertEqual(job.state, IndexJob.State.STOPPED)
        self.assertEqual(job.message, "Stopped by an error: the database went away")
        self.assertIsNone(job.lease_until)

    def test_the_state_counts_what_needs_attention(self):
        HarvestedSource.objects.create(url=DOC_ONE, status="blocked", reason="The source answered 403.", failures=3)
        HarvestedSource.objects.create(url=DOC_TWO, status="ok")
        status = index_status()
        self.assertEqual(status["sources"]["failing_total"], 1)
        self.assertEqual(status["sources"]["failing"][0].url, DOC_ONE)
        self.assertIn({"label": "Fetched", "count": 1}, status["sources"]["statuses"])
        self.assertEqual(status["embeddings"]["label"], "fake@256")
        self.assertGreater(status["documents"]["total"], 0)


@override_settings(FEATURE_FLAGS=FLAGS, CONTENT_INDEX_EMBEDDINGS="")
class IndexAdminTests(TestCase):
    def setUp(self):
        self.main = make_content_main_page(Site.objects.get(is_default_site=True).root_page)
        import_fixture(self.main)
        indexer.rebuild()
        self.admin = get_user_model().objects.create_superuser("admin", "a@example.gov.uk", "x")
        self.client.force_login(self.admin)
        self.url = reverse("govuk_content_index")

    def _menu_labels(self, user):
        from govuk.wagtail_hooks import ContentCatalogueViewSetGroup

        request = RequestFactory().get("/admin/")
        request.user = user
        return [item.label for item in ContentCatalogueViewSetGroup().get_submenu_items() if item.is_shown(request)]

    def test_index_is_in_the_content_catalogue_menu_for_superusers_only(self):
        self.assertEqual(self._menu_labels(self.admin)[-1], "Index")
        moderator = get_user_model().objects.create_user("moderator", "m@example.gov.uk", "x")
        self.assertNotIn("Index", self._menu_labels(moderator))
        response = self.client.get(self.url)
        self.assertContains(response, "Harvest external sources")
        self.assertContains(response, "External sources")

    @override_settings(FEATURE_FLAGS={**FLAGS, "AI": False})
    def test_no_index_with_the_content_index_off(self):
        self.assertNotIn("Index", self._menu_labels(self.admin))
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_others_are_refused(self):
        moderator = get_user_model().objects.create_user("moderator", "m@example.gov.uk", "x")
        moderator.groups.add(Group.objects.get(name="Moderators"))
        self.client.force_login(moderator)
        job = jobs.start(IndexJob.Kind.EMBED)
        requests = [
            ("get", self.url),
            ("post", reverse("govuk_content_index_start")),
            ("post", reverse("govuk_content_index_step", args=[job.pk])),
            ("post", reverse("govuk_content_index_stop", args=[job.pk])),
        ]
        for method, url in requests:
            with self.subTest(url=url):
                response = getattr(self.client, method)(url, {"kind": "embed"})
                self.assertRedirects(response, reverse("wagtailadmin_home"), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual((job.state, job.stepped_at), (IndexJob.State.RUNNING, None))

    def test_start_then_step_with_and_without_javascript(self):
        response = self.client.post(reverse("govuk_content_index_start"), {"kind": "harvest", "force": "1"})
        self.assertRedirects(response, self.url)
        job = IndexJob.objects.get()
        self.assertEqual((job.kind, job.options, job.started_by), ("harvest", {"force": True}, self.admin))
        page = self.client.get(self.url)
        self.assertContains(page, "data-autostart")
        self.assertContains(page, "content-index-jobs.js")

        step_url = reverse("govuk_content_index_step", args=[job.pk])
        with patched_web(site_web()):
            response = self.client.post(step_url, HTTP_ACCEPT="application/json")
            self.assertEqual(response.json()["kind"], "Harvest external sources")
            # A plain form, as without JavaScript: back to the page.
            while IndexJob.objects.get(pk=job.pk).state == IndexJob.State.RUNNING:
                self.assertRedirects(self.client.post(step_url), self.url)
        page = self.client.get(self.url)
        self.assertNotContains(page, "data-autostart")
        self.assertContains(page, "Last job: Harvest external sources, done")

    def test_a_second_start_goes_to_the_unfinished_job(self):
        first = jobs.start(IndexJob.Kind.EMBED)
        response = self.client.post(reverse("govuk_content_index_start"), {"kind": "rebuild"}, follow=True)
        self.assertContains(response, "has not finished")
        self.assertEqual(list(IndexJob.objects.values_list("pk", flat=True)), [first.pk])

    def test_a_busy_job_answers_409_and_stop_ends_it(self):
        job = jobs.start(IndexJob.Kind.EMBED)
        IndexJob.objects.filter(pk=job.pk).update(lease_until=timezone.now() + timedelta(seconds=30))
        response = self.client.post(reverse("govuk_content_index_step", args=[job.pk]), HTTP_ACCEPT="application/json")
        self.assertEqual((response.status_code, response.json()["busy"]), (409, True))
        self.client.post(reverse("govuk_content_index_stop", args=[job.pk]))
        self.assertEqual(IndexJob.objects.get(pk=job.pk).state, IndexJob.State.STOPPED)
