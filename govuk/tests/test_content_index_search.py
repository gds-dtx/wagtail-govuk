"""Searching the content index by words and by meaning, its embeddings, and finding a document by its address."""

import io
import json
from collections import Counter
from io import StringIO
from unittest import mock

from botocore.exceptions import ClientError
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from wagtail.models import Page, Site

from govuk.content_index import embeddings, indexer, search as search_module
from govuk.content_index.embeddings import (
    BedrockEmbedder,
    EmbeddingError,
    FakeEmbedder,
    document_text,
    embed_missing,
    embed_query,
    section_text,
    text_hash,
    wanted_texts,
)
from govuk.content_index.search import (
    HYBRID,
    KEYWORD,
    MAX_QUERY_LENGTH,
    SEMANTIC_OFF,
    SEMANTIC_OK,
    SEMANTIC_UNAVAILABLE,
    SNIPPET_CHARS,
    SearchError,
    SearchHit,
    find_document,
    is_close,
    search,
    search_documents,
)
from govuk.mcp import tools
from govuk.models import (
    AISearchUsage,
    ContentEmbedding,
    ContentEntryExternalPage,
    ContentEntryPolicyPage,
    ContentEntryRequirementsPage,
    ContentPage,
    FrameworkSkillsPage,
    GovukSkill,
    IndexedChunk,
    IndexedDocument,
    SearchSettings,
    TagListingsPage,
)
from govuk.tests.catalogue_helpers import import_fixture, make_content_main_page
from govuk.tests.helpers import (
    find_all_pages,
    make_framework_main_page,
    publish_page,
    text_body,
)

FLAGS = {"SKILLS": True, "FEEDBACK": False, "CATALOGUE": True, "AI": True}
CONCEPTS = {"money": "pay", "payments": "pay", "payment": "pay", "card": "pay", "public": "people", "people": "people"}


class WithFakeModel(TestCase):
    """The index of a few pages, embedded by a fake model that knows ``CONCEPTS``."""

    def setUp(self):
        cache.clear()
        self.fake = FakeEmbedder(concepts=CONCEPTS)
        patcher = mock.patch.object(embeddings, "_fake", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        find_all_pages()
        self.pay = publish_page("GOV.UK Pay", "<h2>Taking payments</h2><p>Take card payments online.</p>")
        self.testing = publish_page("Accessibility", "<h2>Testing</h2><p>Test with assistive technology users.</p>")
        indexer.rebuild()
        embed_missing(embedder=self.fake)


@override_settings(FEATURE_FLAGS=FLAGS)
class SearchTests(TestCase):
    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        find_all_pages(self.site)
        home = self.site.root_page
        self.accessibility = home.add_child(
            instance=ContentPage(
                title="Accessibility",
                slug="accessibility",
                search_description="Making services work for everyone.",
                body=text_body(
                    "<p>Everyone should be able to use a service.</p>"
                    "<h2>Testing</h2><p>Test with assistive technology users.</p>"
                    "<h2>Audits</h2><p>Book an audit before testing in public.</p>"
                ),
            )
        )
        self.accessibility.save_revision().publish()
        self.hosting = publish_page("Hosting", "<p>Use the cloud first. Testing environments too.</p>")
        self.listing = home.add_child(instance=TagListingsPage(title="Procurement frameworks", slug="procurement"))
        self.listing.save_revision().publish()
        indexer.rebuild()

    def test_a_section_is_found_by_its_text(self):
        hits = search_documents("assistive technology")
        self.assertEqual([hit.document.page_id for hit in hits], [self.accessibility.pk])
        self.assertEqual(hits[0].url, self.site.root_url + "/accessibility/")
        self.assertEqual(hits[0].section.heading_path, "Testing")
        self.assertIn("assistive technology", hits[0].snippet)

    def test_words_split_between_the_title_and_a_section_still_match(self):
        hits = search_documents("hosting cloud")
        self.assertEqual([hit.document.page_id for hit in hits], [self.hosting.pk])

    def test_one_result_per_document_with_its_other_matching_sections(self):
        hits = search_documents("testing")
        pages = [hit.document.page_id for hit in hits]
        self.assertEqual(len(pages), len(set(pages)))
        accessibility = next(hit for hit in hits if hit.document.page_id == self.accessibility.pk)
        headings = {accessibility.section.heading_path, *(s.heading_path for s in accessibility.other_sections)}
        self.assertEqual(headings, {"Testing", "Audits"})

    def test_a_page_with_no_text_is_found_by_its_title(self):
        hits = search_documents("procurement")
        self.assertEqual([hit.document.page_id for hit in hits], [self.listing.pk])
        self.assertIsNone(hits[0].section)

    def test_an_exact_title_comes_first(self):
        self.assertEqual(search_documents("accessibility")[0].document.page_id, self.accessibility.pk)

    def test_the_filters_and_the_limit(self):
        self.assertEqual(search_documents("testing", kind="role"), [])
        self.assertEqual(search_documents("testing", origin="external"), [])
        self.assertEqual(len(search_documents("testing", limit=1)), 1)
        self.assertEqual(len(search_documents("testing", limit=500)), 2)  # capped, not refused

    def test_a_long_section_is_shown_around_the_match(self):
        filler = " ".join(["Background."] * 80)
        page = publish_page("Records", f"<p>{filler} Retention schedules apply. {filler}</p>")
        indexer.index_page(page)
        snippet = search_documents("retention schedules")[0].snippet
        self.assertIn("Retention schedules apply.", snippet)
        self.assertTrue(snippet.startswith("… ") and snippet.endswith(" …"))
        self.assertLessEqual(len(snippet), SNIPPET_CHARS + 4)

    def test_queries_that_cannot_be_run(self):
        for query in ("", "   ", "x" * (MAX_QUERY_LENGTH + 1)):
            with self.subTest(query=query[:10]), self.assertRaises(SearchError) as raised:
                search_documents(query)
            self.assertNotIn(query.strip() or "never", str(raised.exception))


@override_settings(FEATURE_FLAGS=FLAGS, CONTENT_INDEX_EMBEDDINGS="fake", CONTENT_INDEX_MIN_SIMILARITY=0.3)
class HybridSearchTests(WithFakeModel):
    def test_a_question_in_other_words_is_found_by_meaning(self):
        question = "How do I take money from the public?"
        self.assertEqual(search(question, mode=KEYWORD).hits, [])
        outcome = search(question, mode=HYBRID)
        self.assertEqual(outcome.semantic, SEMANTIC_OK)
        self.assertEqual(outcome.hits[0].document.title, "GOV.UK Pay")
        self.assertGreater(outcome.hits[0].similarity, 0.3)

    def test_how_each_hit_matched(self):
        hits = {hit.document.title: hit for hit in search("assistive testing", mode=HYBRID).hits}
        self.assertEqual(hits["Accessibility"].matched_words, "every")

    @override_settings(CONTENT_INDEX_EMBEDDINGS="")
    def test_without_embeddings_any_of_the_words_will_do(self):
        outcome = search("I'm trying to find accessibility guidance", mode=HYBRID)
        self.assertEqual(outcome.semantic, SEMANTIC_OFF)
        self.assertEqual(outcome.hits[0].document.title, "Accessibility")
        self.assertEqual(outcome.hits[0].matched_words, "some")
        self.assertIsNone(outcome.hits[0].similarity)

    def test_a_model_that_fails_leaves_the_words(self):
        self.fake.fail = True
        with self.assertLogs("govuk.content_index.search", level="WARNING") as logs:
            outcome = search("assistive technology please", mode=HYBRID)
        self.assertEqual(outcome.semantic, SEMANTIC_UNAVAILABLE)
        self.assertEqual(outcome.hits[0].document.title, "Accessibility")
        self.assertNotIn("assistive", "\n".join(logs.output))

    def test_a_poor_match_by_meaning_alone_is_dropped(self):
        everything = search("poem about cats", mode=HYBRID).hits
        kept = search("poem about cats", mode=HYBRID, min_similarity=0.3).hits
        self.assertTrue(everything)
        self.assertEqual(kept, [])

    def test_one_document_takes_only_so_many_of_the_nearest_sections(self):
        sections = "".join(f"<h2>Card payments {n}</h2><p>Take card payments.</p>" for n in range(4))
        guide = publish_page("Payments guide", sections)
        indexer.index_page(guide)
        embed_missing(embedder=self.fake)
        vector = embeddings.embed_query("card payments", self.fake)
        postgres = connection.vendor == "postgresql"

        def per_document(cap):
            with mock.patch.object(search_module, "MEANING_SECTIONS_PER_DOCUMENT", cap):
                found = search_module._meaning_sections(IndexedChunk.objects.all(), vector, self.fake.key, postgres)
            return Counter(chunk.document.title for chunk, _ in found)

        self.assertEqual(per_document(10)["Payments guide"], 4)
        capped = per_document(2)
        self.assertEqual(capped["Payments guide"], 2)
        self.assertEqual(capped["GOV.UK Pay"], 1)

    def test_hits_leave_the_documents_markdown_unread(self):
        # Each chunk row would carry its own copy; a harvested entry's runs to megabytes.
        for mode in (KEYWORD, HYBRID):
            with self.subTest(mode=mode):
                hits = search("assistive testing", mode=mode).hits
                self.assertTrue(hits)
                for hit in hits:
                    self.assertIn("markdown", hit.document.get_deferred_fields())

    def test_the_mcp_server_searches_by_meaning_too(self):
        results = tools.search(query="take money from the public").results
        self.assertEqual(results[0].title, "GOV.UK Pay")


class CloseTests(SimpleTestCase):
    def _hit(self, matched_words, similarity):
        return SearchHit(document=None, url="", score=0, snippet="", matched_words=matched_words, similarity=similarity)

    def test_every_word_or_alike_enough(self):
        self.assertTrue(is_close(self._hit("every", None), 0.4))
        self.assertTrue(is_close(self._hit(None, 0.5), 0.4))
        self.assertFalse(is_close(self._hit(None, 0.3), 0.4))
        self.assertFalse(is_close(self._hit("some", 0.3), 0.4))

    def test_some_of_the_words_when_there_is_no_meaning_to_go_on(self):
        self.assertTrue(is_close(self._hit("some", None), 0.4, semantic=SEMANTIC_OFF))
        self.assertTrue(is_close(self._hit("some", None), 0.4, semantic=SEMANTIC_UNAVAILABLE))


@override_settings(FEATURE_FLAGS=FLAGS)
class FindDocumentTests(TestCase):
    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        find_all_pages(self.site)
        self.main = make_content_main_page(self.site.root_page)
        import_fixture(self.main)
        self.framework = make_framework_main_page(self.site.root_page)
        self.skills_page = self.framework.add_child(instance=FrameworkSkillsPage(title="Skills", slug="skills"))
        self.skills_page.save_revision().publish()
        self.skill = GovukSkill.objects.create(title="Forensics", body="<p>Evidence.</p>")
        indexer.rebuild()
        self.policy = ContentEntryPolicyPage.objects.get(slug="hosted-policy")
        self.policy_path = self.policy.get_url_parts()[2]

    def test_a_full_address_a_path_and_a_path_without_its_slash(self):
        for url in (
            self.site.root_url + self.policy_path,
            self.policy_path,
            self.policy_path.rstrip("/"),
            self.policy_path.lstrip("/"),
        ):
            with self.subTest(url=url):
                document, fragment = find_document(url)
                self.assertEqual(document.page_id, self.policy.pk)
                self.assertEqual(fragment, "")

    def test_another_port_on_the_same_host_matches(self):
        url = f"http://{self.site.hostname}:8000{self.policy_path}"
        self.assertEqual(find_document(url)[0].page_id, self.policy.pk)

    def test_a_fragment_names_a_section_of_the_page(self):
        document, fragment = find_document(self.policy_path + "#policy-statement")
        self.assertEqual(document.page_id, self.policy.pk)
        self.assertEqual(fragment, "policy-statement")

    def test_a_skill_is_found_by_its_place_in_the_a_to_z(self):
        document, fragment = find_document(self.skills_page.get_url_parts()[2] + "#" + self.skill.slug)
        self.assertEqual(document.skill_id, self.skill.pk)
        self.assertEqual(fragment, "")

    def test_an_external_entry_is_found_by_its_source(self):
        external = ContentEntryExternalPage.objects.get(slug="external-policy")
        document, _ = find_document("https://www.gov.uk/guidance/external-policy/")
        self.assertEqual(document.page_id, external.pk)

    def test_nothing_search_would_not_list(self):
        self.assertIsNotNone(find_document(self.skills_page.get_url_parts()[2]))
        search_settings = SearchSettings.for_site(self.site)
        search_settings.search_scope = SearchSettings.SearchScope.CATALOGUE
        search_settings.save()
        self.assertIsNone(find_document(self.skills_page.get_url_parts()[2]))
        self.assertIsNotNone(find_document(self.policy_path))

    def test_nothing_is_found_elsewhere(self):
        self.assertIsNone(find_document("https://elsewhere.example" + self.policy_path))
        self.assertIsNone(find_document("/no/such/page/"))
        self.assertIsNone(find_document(""))


@override_settings(FEATURE_FLAGS=FLAGS)
class SearchScopeTests(TestCase):
    """Settings > Search's "What AI search finds", for the site's search and the MCP server alike."""

    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        import_fixture(make_content_main_page(self.site.root_page))
        self.page = publish_page("Hosted notes", "<p>Notes about hosting.</p>")
        framework = make_framework_main_page(self.site.root_page)
        framework.add_child(instance=FrameworkSkillsPage(title="Skills", slug="skills")).save_revision().publish()
        GovukSkill.objects.create(title="Hosted skill", body="<p>Hosting.</p>")
        other_root = Page.get_first_root_node().add_child(instance=ContentPage(title="Other", slug="other"))
        self.other = Site.objects.create(hostname="other.example", port=80, root_page=other_root)
        self.other_page = publish_page("Hosted elsewhere", "<p>Hosting.</p>", parent=other_root)
        indexer.rebuild()

    def _titles(self, query="hosted"):
        return {hit.document.title for hit in search(query, limit=25).hits}

    def test_by_default_only_catalogue_entries_and_their_pages(self):
        titles = self._titles()
        self.assertTrue({"Hosted standard", "Hosted policy", "Hosted method"} <= titles)
        self.assertFalse({"Hosted notes", "Hosted skill", "Hosted elsewhere"} & titles)
        self.assertIn("The first point", self._titles("first point"))  # a page within an entry
        self.assertNotIn("Hosted notes", {result.title for result in tools.search(query="hosted", limit=25).results})
        self.assertIsNone(find_document(self.page.get_url_parts()[2]))

    def test_all_pages_adds_the_rest(self):
        find_all_pages(self.site)
        titles = self._titles()
        self.assertTrue({"Hosted standard", "Hosted notes", "Hosted skill"} <= titles)
        self.assertNotIn("Hosted elsewhere", titles)  # its own site is still catalogue entries only
        self.assertEqual(find_document(self.page.get_url_parts()[2])[0].page_id, self.page.pk)

    def test_each_site_has_its_own_setting(self):
        find_all_pages(self.other)
        titles = self._titles()
        self.assertIn("Hosted elsewhere", titles)
        self.assertNotIn("Hosted notes", titles)

    def test_a_withdrawn_entry_is_found_by_its_address_but_not_searched(self):
        entry = ContentEntryRequirementsPage.objects.get(slug="hosted-standard")
        entry.withdrawn = True
        entry.save_revision().publish()
        indexer.rebuild()
        self.assertNotIn("Hosted standard", self._titles())
        self.assertNotIn("The first point", self._titles("first point"))
        self.assertEqual(find_document(entry.get_url_parts()[2])[0].page_id, entry.pk)

    @override_settings(FEATURE_FLAGS={**FLAGS, "CATALOGUE": False})
    def test_without_the_catalogue_every_page_is_found(self):
        indexer.rebuild()
        self.assertTrue({"Hosted notes", "Hosted skill", "Hosted elsewhere"} <= self._titles())


class EmbeddedTextTests(SimpleTestCase):
    def test_a_section_is_embedded_under_its_document_and_heading(self):
        self.assertEqual(
            section_text("Cloud First", "Policy", "Exceptions", " Use the cloud. "),
            "Cloud First › Exceptions\nPolicy\n\nUse the cloud.",
        )
        self.assertEqual(section_text("Page", "", "", "Text"), "Page\n\nText")

    def test_a_document_is_embedded_as_its_card_reads(self):
        self.assertEqual(document_text("GOV.UK Pay", "Product", "Take payments."), "GOV.UK Pay\nProduct\nTake payments.")
        self.assertEqual(document_text("Page", "", ""), "Page")


class BedrockEmbedderTests(TestCase):
    def _embedder(self, client):
        embedder = BedrockEmbedder(embeddings.TITAN_V2, 256, "eu-west-2")
        embedder._clients = {False: client, True: client}
        return embedder

    def test_each_text_is_one_request_to_titan(self):
        client = mock.Mock()
        client.invoke_model.side_effect = lambda **kwargs: {
            "body": io.BytesIO(json.dumps({"embedding": [len(json.loads(kwargs["body"])["inputText"])]}).encode())
        }
        vectors = self._embedder(client).embed(["one", "three"])
        self.assertEqual(vectors, [[3], [5]])
        sent = json.loads(client.invoke_model.call_args_list[0].kwargs["body"])
        self.assertEqual((sent["dimensions"], sent["normalize"]), (256, True))
        self.assertEqual(client.invoke_model.call_args.kwargs["modelId"], embeddings.TITAN_V2)

    def test_titans_calls_and_tokens_are_counted_by_day(self):
        client = mock.Mock()
        client.invoke_model.side_effect = lambda **kwargs: {
            "body": io.BytesIO(json.dumps({"embedding": [0.0], "inputTextTokenCount": 7}).encode())
        }
        embedder = self._embedder(client)
        embedder.embed(["one", "two", "three"])
        embedder.embed(["a question"], query=True)
        row = AISearchUsage.objects.get()
        self.assertEqual((row.embedding_calls, row.embedding_tokens), (4, 28))
        self.assertEqual(row.total_tokens, 0)  # not Claude's, so not in the budget

    def test_a_refusal_is_an_embedding_error_without_the_text(self):
        client = mock.Mock()
        client.invoke_model.side_effect = ClientError({"Error": {"Code": "ThrottlingException"}}, "InvokeModel")
        with self.assertRaises(EmbeddingError) as raised:
            self._embedder(client).embed(["a private question"], query=True)
        self.assertIn("ThrottlingException", str(raised.exception))
        self.assertNotIn("private", str(raised.exception))

    def test_only_titan_v2_at_its_own_lengths(self):
        with self.assertRaises(ImproperlyConfigured):
            BedrockEmbedder("cohere.embed-english-v3", 1024, "eu-west-2")
        with self.assertRaises(ImproperlyConfigured):
            BedrockEmbedder(embeddings.TITAN_V2, 300, "eu-west-2")
        self.assertEqual(BedrockEmbedder(embeddings.TITAN_V2, 1024, "eu-west-2").key, f"{embeddings.TITAN_V2}@1024")

    @override_settings(CONTENT_INDEX_EMBEDDINGS="")
    def test_off_unless_configured(self):
        self.assertIsNone(embeddings.get_embedder())

    @override_settings(CONTENT_INDEX_EMBEDDINGS="something")
    def test_an_unknown_backend_is_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            embeddings.get_embedder()


class QueryCacheTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_a_query_is_embedded_once_and_kept_under_its_hash(self):
        fake = FakeEmbedder()
        with mock.patch.object(cache, "set", wraps=cache.set) as cache_set:
            first = embed_query("a private question", fake)
            second = embed_query("a private question", fake)
        self.assertEqual(first, second)
        self.assertEqual(fake.calls, [(1, True)])
        key = cache_set.call_args.args[0]
        self.assertNotIn("private", key)


@override_settings(FEATURE_FLAGS=FLAGS, CONTENT_INDEX_EMBEDDINGS="fake")
class EmbeddingStoreTests(TestCase):
    def setUp(self):
        self.page = publish_page(
            "Payments", "<h2>Taking payments</h2><p>Take card payments online.</p><h2>Refunds</h2><p>Give money back.</p>"
        )
        indexer.rebuild()

    def test_the_indexer_records_the_hash_of_what_is_embedded(self):
        document = IndexedDocument.objects.get(page_id=self.page.pk)
        self.assertEqual(document.embedding_hash, text_hash(document_text(document.title, "", document.description)))
        for chunk in document.chunks.all():
            self.assertEqual(chunk.embedding_hash, text_hash(section_text("Payments", "", chunk.heading_path, chunk.text)))
        wanted, stale = wanted_texts()
        self.assertEqual(stale, 0)
        self.assertIn(document.embedding_hash, wanted)

    def test_only_new_and_changed_text_is_embedded(self):
        fake = FakeEmbedder()
        first = embed_missing(embedder=fake)
        stored = ContentEmbedding.objects.filter(model=fake.key).count()
        self.assertEqual(first.counts["embedded"], stored)
        self.assertGreater(stored, 0)
        self.assertEqual(embed_missing(embedder=fake).counts["embedded"], 0)

        self.page.body = text_body("<h2>Taking payments</h2><p>Take card payments online.</p><h2>Refunds</h2><p>Changed.</p>")
        self.page.save_revision().publish()
        indexer.rebuild()
        again = embed_missing(embedder=fake)
        # The changed section, and nothing else: the document's card is the same.
        self.assertEqual(again.counts["embedded"], 1)
        self.assertEqual(again.counts["removed"], 1)

    def test_a_forced_rebuild_embeds_nothing_again(self):
        fake = FakeEmbedder()
        embed_missing(embedder=fake)
        indexer.rebuild(force=True)
        self.assertEqual(embed_missing(embedder=fake).counts["embedded"], 0)

    def test_a_dry_run_writes_nothing(self):
        result = embed_missing(embedder=FakeEmbedder(), dry_run=True)
        self.assertGreater(result.counts["embedded"], 0)
        self.assertFalse(ContentEmbedding.objects.exists())

    def test_a_failing_model_is_given_up_on(self):
        fake = FakeEmbedder(fail=True)
        with mock.patch.object(embeddings, "BATCH_SIZE", 1):
            result = embed_missing(embedder=fake)
        self.assertEqual(len(fake.calls), embeddings.MAX_FAILED_BATCHES)
        self.assertEqual(result.counts["failed"], len(wanted_texts()[0]))
        self.assertFalse(ContentEmbedding.objects.exists())

    def test_a_row_whose_hash_is_of_other_text_is_stale(self):
        IndexedChunk.objects.filter(document__page_id=self.page.pk).update(embedding_hash="0" * 64)
        result = embed_missing(embedder=FakeEmbedder())
        self.assertGreater(result.counts["stale"], 0)


@override_settings(FEATURE_FLAGS=FLAGS, CONTENT_INDEX_EMBEDDINGS="fake")
class EmbedCommandTests(TestCase):
    def setUp(self):
        publish_page("Payments", "<p>Take card payments online.</p>")
        self.fake = FakeEmbedder()
        patcher = mock.patch.object(embeddings, "_fake", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_rebuild_embeds_at_the_end(self):
        out = StringIO()
        call_command("rebuild_content_index", stdout=out)
        self.assertIn("Embeddings: ", out.getvalue())
        self.assertTrue(ContentEmbedding.objects.filter(model=self.fake.key).exists())

    def test_the_rebuild_can_leave_it(self):
        call_command("rebuild_content_index", "--no-embed", stdout=StringIO())
        self.assertFalse(ContentEmbedding.objects.exists())

    def test_the_embed_command_reports(self):
        indexer.rebuild()
        out = StringIO()
        call_command("embed_content_index", "--dry-run", stdout=out)
        self.assertIn("Dry run, nothing written: Embeddings: ", out.getvalue())
        self.assertIn("to embed", out.getvalue())
        call_command("embed_content_index", stdout=out)
        self.assertTrue(ContentEmbedding.objects.exists())

    def test_a_failure_fails_the_command(self):
        indexer.rebuild()
        self.fake.fail = True
        with self.assertRaisesMessage(CommandError, "could not be embedded"):
            call_command("embed_content_index", stdout=StringIO(), stderr=StringIO())

    @override_settings(CONTENT_INDEX_EMBEDDINGS="")
    def test_it_refuses_with_embeddings_off(self):
        with self.assertRaisesMessage(CommandError, "CONTENT_INDEX_EMBEDDINGS"):
            call_command("embed_content_index")
