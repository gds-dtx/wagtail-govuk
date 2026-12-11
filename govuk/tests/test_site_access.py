"""Settings > Site access: the switch that puts the whole site behind sign-in."""

from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from wagtail.models import Page, Site

from govuk.models import SiteAccessSettings
from govuk.tests.helpers import publish_page


class SignInRequiredTests(TestCase):
    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        self.page = publish_page("Beta page", "<p>Only for testers.</p>")
        self.access = SiteAccessSettings.for_site(self.site)

    def require_sign_in(self):
        self.access.require_sign_in = True
        self.access.save()

    def assertSentToSignIn(self, path, response=None):
        response = response or self.client.get(path)
        self.assertEqual(response.status_code, 302, path)
        location = urlsplit(response["Location"])
        self.assertEqual(location.path, "/login/", path)
        self.assertEqual(parse_qs(location.query)["next"], [path])

    def test_off_by_default(self):
        self.assertEqual(self.client.get(self.page.url).status_code, 200)

    def test_readers_who_are_not_signed_in_are_sent_to_sign_in(self):
        self.require_sign_in()
        for path in (self.page.url, "/search/?q=beta", "/sitemap.xml", "/documents/1/x.pdf"):
            with self.subTest(path):
                self.assertSentToSignIn(path)

    def test_signed_in_readers_see_the_site(self):
        self.require_sign_in()
        self.client.force_login(get_user_model().objects.create_user("tester"))
        response = self.client.get(self.page.url)
        self.assertContains(response, "Only for testers.")

    def test_pages_stay_public_to_wagtail(self):
        # Listings, the content index and MCP all filter on public().
        self.require_sign_in()
        self.assertTrue(Page.objects.public().filter(pk=self.page.pk).exists())

    def test_sign_in_and_what_it_needs_stay_open(self):
        self.require_sign_in()
        for path in ("/api/health/", "/robots.txt", "/.well-known/security.txt", "/login/", "/admin/"):
            with self.subTest(path):
                response = self.client.get(path)
                self.assertFalse(
                    response.status_code == 302 and response["Location"].startswith("/login/"),
                    path,
                )

    def test_a_path_that_merely_starts_with_an_exempt_word_is_closed(self):
        self.require_sign_in()
        self.assertSentToSignIn("/admin-guidance/")

    def test_api_calls_with_a_token_are_left_to_the_api(self):
        self.require_sign_in()
        self.assertSentToSignIn("/api/pages/")
        self.assertSentToSignIn(
            "/api/pages/", self.client.get("/api/pages/", HTTP_AUTHORIZATION="Basic abc123")
        )
        # A malformed bearer header is refused by the API's own authentication.
        response = self.client.get("/api/pages/", HTTP_AUTHORIZATION="Bearer one two")
        self.assertEqual(response.status_code, 401)
