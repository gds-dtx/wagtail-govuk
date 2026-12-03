from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from wagtail.models import Site

from govuk.cookies import POLICY_COOKIE
from govuk.models import AnalyticsSettings, CookieSettings
from govuk.tests.helpers import publish_page

GOOGLE_ANALYTICS_ON = {"GOOGLE_ANALYTICS": True}


class CookiesTests(TestCase):
    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        self.page_url = publish_page("Guidance", "<p>Text</p>").relative_url(self.site)

    def turn_on_google_analytics(self):
        analytics = AnalyticsSettings.for_site(self.site)
        analytics.enabled = True
        analytics.measurement_id = "G-TEST123"
        analytics.save()

    @override_settings(FEATURE_FLAGS={})
    def test_off_without_a_module(self):
        self.turn_on_google_analytics()  # stored, but the flag is off

        self.assertNotContains(self.client.get(self.page_url), 'id="cookie-banner"')
        page = self.client.get("/cookies/")
        self.assertContains(page, "Strictly necessary cookies")
        self.assertNotContains(page, "Save cookie settings")

        cookie_settings = CookieSettings.for_site(self.site)
        cookie_settings.show_cookies_page = False
        cookie_settings.save()
        self.assertEqual(self.client.get("/cookies/").status_code, 404)
        publish_page("Cookies", "<p>Our own cookie statement</p>")
        self.assertContains(self.client.get("/cookies/"), "Our own cookie statement")

    @override_settings(FEATURE_FLAGS=GOOGLE_ANALYTICS_ON)
    def test_google_analytics_asks_then_loads(self):
        self.turn_on_google_analytics()

        page = self.client.get(self.page_url)
        self.assertContains(page, "Accept analytics cookies")
        self.assertContains(page, 'data-ga-id="G-TEST123" data-consent="no"')

        response = self.client.post("/cookies/", {"cookies": "accept", "next": self.page_url})
        self.assertRedirects(response, f"{self.page_url}?cookie_consent=accepted", status_code=303)
        self.assertEqual(response.cookies[POLICY_COOKIE].value, "1|analytics:yes")

        page = self.client.get(self.page_url)
        self.assertNotContains(page, 'id="cookie-banner"')
        self.assertContains(page, 'data-consent="yes"')
        self.assertContains(self.client.get("/cookies/"), "_ga_TEST123")

        cookie_settings = CookieSettings.for_site(self.site)
        cookie_settings.consent_version = 2
        cookie_settings.save()
        page = self.client.get(self.page_url)
        self.assertContains(page, "Accept analytics cookies")
        self.assertContains(page, 'data-consent="no"')

    def test_measurement_id_required_when_enabled(self):
        with self.assertRaises(ValidationError):
            AnalyticsSettings(site=self.site, enabled=True).full_clean()
