"""Syncing a content main page from its catalogue repo: the repo's catalogue, exactly, and only what changed."""

from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from wagtail.contrib.redirects.models import Redirect
from wagtail.models import Page, Revision, Site

from govuk.catalogue import import_job, sync as sync_module, sync_job
from govuk.catalogue.bundle import GuidanceSyncError
from govuk.catalogue.sync import sync_catalogue
from govuk.models import (
    AdminJob,
    CatalogueSync,
    CatalogueType,
    ContentEntryGenericPage,
    ContentEntryPolicyPage,
    ContentEntryRequirementsPage,
    ContentGroupPage,
    ContentGuidePage,
    ContentRequirementPage,
    GovukTag,
)
from govuk.tests.catalogue_helpers import (
    CATALOGUE_REPOSITORY,
    OTHER_COMMIT,
    FakeGitHub,
    _entry,
    catalogue_files,
    catalogue_flags,
    import_fixture,
    make_content_main_page,
)
from govuk.tests.helpers import run_admin_job


def _tree(main_page) -> list[tuple]:
    return [
        (page.url_path[len(main_page.url_path) :], type(page).__name__)
        for page in Page.objects.descendant_of(main_page).specific().order_by("path")
    ]


@override_settings(FEATURE_FLAGS=catalogue_flags())
class SyncTestCase(TestCase):
    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        self.page = make_content_main_page(self.site.root_page)
        self.sync_row = CatalogueSync.objects.create(main_page=self.page, repository=CATALOGUE_REPOSITORY)
        self.github = FakeGitHub()

    def sync(self, **kwargs):
        return sync_catalogue(self.page, github=self.github, **kwargs)

    def change(self, path, data, *, commit=OTHER_COMMIT):
        """A new commit of the catalogue repo, with ``path`` changed (None deletes it)."""
        if data is None:
            self.github.catalogue.pop(path)
        else:
            self.github.catalogue[path] = data
        self.github.commit = commit

    def revisions(self, page) -> int:
        return Revision.page_revisions.filter(object_id=str(page.pk)).count()


class FirstSyncTests(SyncTestCase):
    def test_it_makes_what_an_import_makes_and_the_draft(self):
        result = self.sync()
        other = make_content_main_page(self.site.root_page, title="Imported", slug="imported")
        import_fixture(other)
        imported = _tree(other)
        synced = _tree(self.page)
        self.assertEqual([row for row in synced if not row[0].startswith("a-draft/")], imported)
        self.assertIn(("a-draft/", "ContentEntryExternalPage"), synced)
        self.assertFalse(Page.objects.get(slug="a-draft").live)
        self.assertEqual(result.kept, 1)  # broken-entry, which never had a page

    def test_it_records_what_it_found(self):
        self.sync()
        self.sync_row.refresh_from_db()
        self.assertEqual(self.sync_row.commit, self.github.commit)
        self.assertEqual(self.sync_row.source_commits, {"example/guide-repo@main": self.github.guide_commit})
        self.assertIn("hosted-standard", self.sync_row.entry_hashes)
        self.assertNotIn("broken-entry", self.sync_row.entry_hashes)
        self.assertEqual(self.sync_row.counts["kept"], 1)
        self.assertEqual(self.sync_row.error, "")
        self.assertIsNotNone(self.sync_row.last_success_at)

    def test_it_refuses_while_there_is_another_main_page(self):
        make_content_main_page(self.site.root_page, title="Other", slug="other")
        with self.assertRaises(GuidanceSyncError):
            self.sync()
        self.sync_row.refresh_from_db()
        self.assertIn("more than one content main page", self.sync_row.error)


class ChangeTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        # broken-entry fixed, so an unchanged repo counts as up to date.
        self.github.catalogue.pop("entries/broken-entry.yml")
        self.sync()

    def test_an_unchanged_repo_is_left_alone(self):
        standard = ContentEntryRequirementsPage.objects.get(slug="hosted-standard")
        before = self.revisions(standard)
        result = self.sync()
        self.assertTrue(result.up_to_date)
        self.assertEqual(self.revisions(standard), before)
        self.assertEqual(self.github.calls.count(CATALOGUE_REPOSITORY), 3)  # two resolves and a download

    def test_forcing_it_still_leaves_unchanged_entries_alone(self):
        standard = ContentEntryRequirementsPage.objects.get(slug="hosted-standard")
        before = self.revisions(standard)
        result = self.sync(force=True)
        self.assertFalse(result.up_to_date)
        self.assertEqual(self.revisions(standard), before)
        self.assertEqual(result.result.skipped, 9)  # the draft too

    def test_a_new_sync_version_rewrites_every_entry(self):
        standard = ContentEntryRequirementsPage.objects.get(slug="hosted-standard")
        before = self.revisions(standard)
        with mock.patch.object(sync_module, "SYNC_VERSION", sync_module.SYNC_VERSION + 1):
            self.assertFalse(self.sync().up_to_date)
        self.assertGreater(self.revisions(standard), before)

    def test_only_the_changed_entry_is_rewritten(self):
        standard = ContentEntryRequirementsPage.objects.get(slug="hosted-standard")
        policy = ContentEntryPolicyPage.objects.get(slug="hosted-policy")
        standard_before, policy_before = self.revisions(standard), self.revisions(policy)
        self.change(
            "content/hosted-policy/index.md",
            self.github.catalogue["content/hosted-policy/index.md"].replace(b"Read this first.", b"Read this."),
        )
        result = self.sync()
        self.assertEqual(self.revisions(standard), standard_before)
        self.assertEqual(self.revisions(policy), policy_before + 1)
        self.assertEqual(result.result.skipped, 8)

    def test_what_leaves_the_repo_is_deleted(self):
        cases = [
            ("an entry", "entries/external-policy.yml", lambda: Page.objects.filter(slug="external-policy")),
            ("a page within one", "content/hosted-standard/second-point.md", lambda: ContentRequirementPage.objects.filter(slug="second-point")),
        ]
        for label, path, pages in cases:
            with self.subTest(label):
                self.assertTrue(pages().exists())
                self.change(path, None, commit=f"{len(self.github.catalogue):040d}")
                if path.endswith("second-point.md"):
                    manifest = self.github.catalogue["content/hosted-standard/guidance.yml"]
                    self.github.catalogue["content/hosted-standard/guidance.yml"] = manifest.replace(
                        b"  - second-point.md\n", b""
                    )
                self.assertEqual(self.sync().result.deleted, 1)
                self.assertFalse(pages().exists())

    def test_a_group_and_a_type_that_leave_the_vocabularies_are_deleted(self):
        vocabularies = self.github.catalogue["vocabularies.yml"]
        vocabularies = vocabularies.replace(b"  tools:\n    label: Tools\n", b"")
        vocabularies = vocabularies.replace(b"  product: {label: Product, plural: Products, layout: tool}\n", b"")
        self.change("vocabularies.yml", vocabularies)
        self.github.catalogue.pop("entries/linked-tool.yml")
        self.sync()
        self.assertFalse(ContentGroupPage.objects.filter(slug="tools").exists())
        self.assertFalse(CatalogueType.objects.filter(key="product").exists())

    def test_a_tag_is_relabelled_but_never_deleted(self):
        vocabularies = self.github.catalogue["vocabularies.yml"].replace(b"cloud: {label: Cloud}", b"cloud: {label: Cloud hosting}")
        self.change("vocabularies.yml", vocabularies.replace(b"  security: {label: Security}\n", b""))
        self.github.catalogue["entries/hosted-standard.yml"] = self.github.catalogue[
            "entries/hosted-standard.yml"
        ].replace(b"[cloud, security]", b"[cloud]")
        self.github.catalogue["entries/hosted-policy.yml"] = self.github.catalogue[
            "entries/hosted-policy.yml"
        ].replace(b"[security]", b"[cloud]")
        self.sync()
        self.assertEqual(GovukTag.objects.get(slug="cloud").name, "Cloud hosting")
        self.assertTrue(GovukTag.objects.filter(slug="security").exists())

    def test_an_entry_that_cannot_be_read_keeps_its_page_until_it_can(self):
        self.change("entries/hosted-policy.yml", b"id: hosted-policy\ntitle: Broken\n")
        result = self.sync()
        self.assertEqual(result.kept, 1)
        self.assertTrue(ContentEntryPolicyPage.objects.get(slug="hosted-policy").live)
        self.sync_row.refresh_from_db()
        self.assertTrue(any("hosted-policy" in warning for warning in self.sync_row.warnings))
        # Nothing new, but it is not up to date while an entry is kept.
        self.assertFalse(self.sync().up_to_date)

    def test_an_entry_whose_repo_cannot_be_read_keeps_its_pages(self):
        self.github.failing.add("example/guide-repo")
        self.change("entries/hosted-policy.yml", self.github.catalogue["entries/hosted-policy.yml"] + b"\n")
        result = self.sync()
        self.assertEqual(result.kept, 1)
        self.assertTrue(Page.objects.get(slug="repo-guide").live)
        self.assertTrue(ContentGuidePage.objects.filter(slug="escalation").exists())

    def test_a_draft_is_unpublished_and_published_again(self):
        entry = self.github.catalogue["entries/hosted-standard.yml"]
        self.change("entries/hosted-standard.yml", entry + b"status: draft\n")
        self.sync()
        pages = Page.objects.descendant_of(Page.objects.get(slug="hosted-standard"), inclusive=True)
        self.assertEqual(pages.count(), 3)
        self.assertFalse(pages.live().exists())

        self.change("entries/hosted-standard.yml", entry, commit="d" * 40)
        self.sync()
        self.assertEqual(pages.live().count(), 3)

    def test_withdrawn_stays_live(self):
        entry = self.github.catalogue["entries/hosted-standard.yml"]
        self.change("entries/hosted-standard.yml", entry + b"status: withdrawn\n")
        self.sync()
        page = ContentEntryRequirementsPage.objects.get(slug="hosted-standard")
        self.assertTrue(page.live)
        self.assertTrue(page.withdrawn)

    def test_a_new_layout_replaces_the_page_at_the_same_address(self):
        old = ContentEntryPolicyPage.objects.get(slug="hosted-policy")
        self.change(
            "entries/hosted-policy.yml",
            _entry(
                "hosted-policy",
                type="policy",
                layout="generic",
                groups="[rules]",
                tags="[security]",
                source="\n  type: hosted\n  name: tech.gov.uk\n  path: content/hosted-policy",
            ),
        )
        self.sync()
        self.assertFalse(ContentEntryPolicyPage.objects.filter(pk=old.pk).exists())
        self.assertEqual(ContentEntryGenericPage.objects.get(slug="hosted-policy").url_path, old.url_path)

    def test_reordered_points_keep_their_pages_and_are_renumbered(self):
        first = ContentRequirementPage.objects.get(slug="first-point")
        manifest = self.github.catalogue["content/hosted-standard/guidance.yml"]
        self.change(
            "content/hosted-standard/guidance.yml",
            manifest.replace(b"  - first-point.md\n  - second-point.md\n", b"  - second-point.md\n  - first-point.md\n"),
        )
        self.sync()
        points = list(
            ContentRequirementPage.objects.child_of(Page.objects.get(slug="hosted-standard")).order_by("path")
        )
        self.assertEqual([p.slug for p in points], ["second-point", "first-point"])
        self.assertEqual(points[1].pk, first.pk)
        self.assertFalse(Redirect.objects.exists())

    def test_a_moved_file_moves_its_page_with_a_redirect(self):
        escalation = ContentGuidePage.objects.get(slug="escalation")
        old_url = escalation.url
        self.github.guide["guidance.yml"] = self.github.guide["guidance.yml"].replace(
            b"                    pages: [topics/alerting/escalation.md]\n",
            b"                  - path: topics/alerting/escalation.md\n",
        ).replace(
            b"    pages: [topics/alerting/escalation.md]\n", b"  - path: topics/alerting/escalation.md\n"
        )
        self.github.guide_commit = "e" * 40
        self.sync()
        moved = ContentGuidePage.objects.get(pk=escalation.pk)
        self.assertEqual(moved.get_parent().slug, "repo-guide")
        self.assertTrue(Redirect.objects.filter(old_path=old_url.rstrip("/")).exists())

    def test_a_renamed_file_is_a_new_page(self):
        first = ContentRequirementPage.objects.get(slug="first-point")
        files = self.github.catalogue
        files["content/hosted-standard/point-one.md"] = files.pop("content/hosted-standard/first-point.md")
        files["content/hosted-standard/guidance.yml"] = files["content/hosted-standard/guidance.yml"].replace(
            b"first-point.md", b"point-one.md"
        )
        files["content/hosted-standard/index.md"] = files["content/hosted-standard/index.md"].replace(
            b"first-point.md", b"point-one.md"
        )
        self.github.commit = OTHER_COMMIT
        self.sync()
        self.assertFalse(ContentRequirementPage.objects.filter(pk=first.pk).exists())
        self.assertEqual(ContentRequirementPage.objects.get(slug="point-one").source_path, "point-one.md")

    def test_a_repo_that_cannot_be_read_changes_nothing(self):
        before = _tree(self.page)
        self.github.failing.add(CATALOGUE_REPOSITORY)
        with self.assertRaises(GuidanceSyncError):
            self.sync()
        self.assertEqual(_tree(self.page), before)
        self.sync_row.refresh_from_db()
        self.assertIn("unavailable", self.sync_row.error)
        self.github.failing.clear()
        self.assertFalse(self.sync().up_to_date)
        self.sync_row.refresh_from_db()
        self.assertEqual(self.sync_row.error, "")


class MainPageOrderTests(SyncTestCase):
    def test_a_new_entry_takes_its_place_in_the_repo_order(self):
        self.sync()
        self.change(
            "entries/a-alpha.yml",
            _entry(
                "a-alpha",
                type="policy",
                source="\n  type: external\n  name: GOV.UK\n  path: https://www.gov.uk/aa",
            ),
        )
        self.sync()
        entries = [path for path, _ in _tree(self.page) if path.count("/") == 1]
        self.assertEqual(entries[:4], ["rules/", "tools/", "methods/", "a-alpha/"])

    def test_the_main_pages_own_pages_are_left_where_they_are(self):
        from govuk.models import ContentPage

        own = self.page.add_child(instance=ContentPage(title="About", slug="about"))
        self.sync()
        self.assertTrue(ContentPage.objects.filter(pk=own.pk).exists())
        self.assertEqual(Page.objects.child_of(self.page).order_by("path").first().pk, own.pk)

    def test_an_entry_cannot_take_the_address_of_one_of_its_pages(self):
        from govuk.models import ContentPage

        self.page.add_child(instance=ContentPage(title="Hosted policy", slug="hosted-policy"))
        self.sync()
        self.sync_row.refresh_from_db()
        self.assertTrue(any("rename it" in warning for warning in self.sync_row.warnings))




class CommandTests(SyncTestCase):
    def run_command(self, *args):
        out = StringIO()
        with mock.patch.object(sync_module, "GitHub", return_value=self.github):
            call_command("sync_content_catalogue", *args, stdout=out)
        return out.getvalue()

    def test_it_syncs_then_finds_nothing_new(self):
        self.github.catalogue.pop("entries/broken-entry.yml")
        self.assertIn("Synced aaaaaaa.", self.run_command())
        self.assertTrue(Page.objects.filter(slug="hosted-standard").exists())
        self.assertIn("Already up to date at aaaaaaa.", self.run_command())
        self.assertIn("Synced aaaaaaa.", self.run_command("--force"))

    def test_its_warnings_are_listed(self):
        self.assertIn("- entries/broken-entry.yml", self.run_command())

    def test_a_failed_sync_is_an_error(self):
        self.github.failing.add(CATALOGUE_REPOSITORY)
        with self.assertRaisesMessage(CommandError, "example/catalogue is unavailable"):
            self.run_command()
        job = AdminJob.objects.get(kind=AdminJob.Kind.CATALOGUE_SYNC)
        self.assertEqual(job.state, AdminJob.State.DONE)

    def test_a_running_import_is_left_to_finish(self):
        import_job.start(self.page, catalogue_files())
        with self.assertRaisesMessage(CommandError, "not synced while 'Import a catalogue' is running"):
            self.run_command()

    def test_nothing_to_sync_is_not_an_error(self):
        self.sync_row.delete()
        self.assertIn("No content main page syncs", self.run_command())
        with override_settings(FEATURE_FLAGS=catalogue_flags(enabled=False)):
            self.assertIn("The content catalogue is off", self.run_command())


class SyncJobTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw")
        self.client.force_login(self.admin)

    def test_sync_now_runs_as_an_admin_job(self):
        job = sync_job.start(self.page, user=self.admin)
        with mock.patch.object(sync_module, "GitHub", return_value=self.github):
            response = run_admin_job(self.client, job)
        job.refresh_from_db()
        self.assertEqual(job.state, AdminJob.State.DONE)
        self.assertEqual(job.counts["created"], 19)
        self.assertTrue(Page.objects.filter(slug="hosted-standard").exists())
        self.assertContains(response, "Synced aaaaaaa.")

    def test_a_failure_is_shown_and_recorded(self):
        self.github.failing.add(CATALOGUE_REPOSITORY)
        job = sync_job.start(self.page, user=self.admin)
        with mock.patch.object(sync_module, "GitHub", return_value=self.github):
            response = run_admin_job(self.client, job)
        self.assertContains(response, "The sync failed: example/catalogue is unavailable")
        self.sync_row.refresh_from_db()
        self.assertIn("unavailable", self.sync_row.error)


class AdminTestCase(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw")
        self.client.force_login(self.admin)
        self.sync_url = reverse("govuk_catalogue_sync", args=[self.page.pk])

    def patched(self):
        return mock.patch.object(sync_module, "GitHub", return_value=self.github)


class ReadOnlyTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.sync()

    def test_synced_pages_can_only_be_viewed_even_by_a_superuser(self):
        for page in (
            ContentEntryPolicyPage.objects.get(slug="hosted-policy"),
            ContentGroupPage.objects.get(slug="rules"),
            ContentRequirementPage.objects.get(slug="first-point"),
        ):
            with self.subTest(page=page.slug):
                perms = Page.objects.get(pk=page.pk).permissions_for_user(self.admin)
                self.assertTrue(perms.can_edit())  # opens, read-only under the lock
                for action in ("can_delete", "can_move", "can_copy", "can_unpublish", "can_publish", "can_add_subpage"):
                    self.assertFalse(getattr(perms, action)(), action)
                self.assertTrue(perms.page_locked())

    def test_the_edit_view_says_where_to_change_it_and_is_locked(self):
        page = ContentEntryPolicyPage.objects.get(slug="hosted-policy")
        url = reverse("wagtailadmin_pages:edit", args=[page.pk])
        response = self.client.get(url)
        self.assertContains(response, "This page is synced from")
        # The view refuses to save a page locked for its user.
        self.assertTrue(response.context["view"].locked_for_user)

    def test_entries_and_groups_cannot_be_added_but_content_pages_can(self):
        from govuk.models import ContentPage

        self.assertFalse(ContentEntryPolicyPage.can_create_at(self.page))
        self.assertFalse(ContentGroupPage.can_create_at(self.page))
        self.assertTrue(ContentPage.can_create_at(self.page))
        self.assertTrue(self.page.permissions_for_user(self.admin).can_add_subpage())
        self.assertFalse(ContentRequirementPage.can_create_at(ContentEntryRequirementsPage.objects.get(slug="hosted-standard")))

    def test_the_vocabularies_are_read_only(self):
        product = CatalogueType.objects.get(key="product")
        url = reverse("wagtailsnippets_govuk_cataloguetype:edit", args=[product.pk])
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(reverse("wagtailsnippets_govuk_cataloguetype:list")).status_code, 200)

    def test_the_import_goes_to_the_sync_instead(self):
        response = self.client.get(reverse("govuk_catalogue_import", args=[self.page.pk]))
        self.assertRedirects(response, self.sync_url, fetch_redirect_response=False)

    def test_the_page_import_will_not_write_into_it(self):
        from govuk.page_import_export import _find_or_create_page

        for slug, parent in (("hosted-policy", self.page), ("new-entry", self.page)):
            with self.subTest(slug=slug), self.assertRaises(PermissionError):
                _find_or_create_page(
                    slug=slug,
                    model_class=ContentEntryPolicyPage,
                    parent_page=parent,
                    site_root=self.site.root_page,
                    user=self.admin,
                )

    def test_the_main_page_shows_the_sync(self):
        response = self.client.get(reverse("wagtailadmin_pages:edit", args=[self.page.pk]))
        self.assertContains(response, f'href="https://github.com/{CATALOGUE_REPOSITORY}"')
        self.assertContains(response, "Sync now or stop syncing")
        self.assertNotContains(response, "Import a catalogue</a>")


class StartSyncingTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.sync_row.delete()

    def test_a_page_with_no_entries_starts_syncing(self):
        with self.patched():
            response = self.client.post(self.sync_url, {"repository": CATALOGUE_REPOSITORY, "branch": ""})
            self.assertRedirects(response, self.sync_url, fetch_redirect_response=False)
            row = CatalogueSync.objects.get(main_page=self.page)
            self.assertEqual((row.repository, row.branch), (CATALOGUE_REPOSITORY, "main"))
            run_admin_job(self.client, AdminJob.objects.get(kind=AdminJob.Kind.CATALOGUE_SYNC))
        self.assertTrue(Page.objects.filter(slug="hosted-standard").exists())

    def test_a_page_with_entries_cannot(self):
        import_fixture(self.page)
        response = self.client.get(self.sync_url)
        self.assertContains(response, "already has groups or entries")
        self.client.post(self.sync_url, {"repository": CATALOGUE_REPOSITORY})
        self.assertFalse(CatalogueSync.objects.exists())

    def test_a_repo_that_cannot_be_reached_is_said_so(self):
        self.github.failing.add(CATALOGUE_REPOSITORY)
        with self.patched():
            response = self.client.post(self.sync_url, {"repository": CATALOGUE_REPOSITORY})
        self.assertContains(response, "example/catalogue is unavailable")
        self.assertFalse(CatalogueSync.objects.exists())


class SyncNowAndStopTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.sync()

    def test_sync_now_runs_in_full(self):
        with self.patched():
            self.client.post(self.sync_url)
            job = AdminJob.objects.filter(kind=AdminJob.Kind.CATALOGUE_SYNC).latest("pk")
            self.assertTrue(job.options["force"])
            response = run_admin_job(self.client, job)
        self.assertContains(response, "Synced aaaaaaa.")

    def test_stop_syncing_deletes_what_it_made_and_keeps_the_rest(self):
        from govuk.models import ContentPage

        own = self.page.add_child(instance=ContentPage(title="About", slug="about"))
        stop_url = reverse("govuk_catalogue_sync_stop", args=[self.page.pk])
        self.assertContains(self.client.get(stop_url), "This deletes 3 groups")
        self.client.post(stop_url)
        response = run_admin_job(self.client, AdminJob.objects.get(kind=AdminJob.Kind.CATALOGUE_UNSYNC))
        self.assertContains(response, "Stopped syncing.")
        self.assertFalse(CatalogueSync.objects.exists())
        self.assertEqual(list(Page.objects.child_of(self.page).values_list("pk", flat=True)), [own.pk])
        self.assertTrue(CatalogueType.objects.filter(key="product").exists())
        product = CatalogueType.objects.get(key="product")
        url = reverse("wagtailsnippets_govuk_cataloguetype:edit", args=[product.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
