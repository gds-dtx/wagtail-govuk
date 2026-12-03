"""Settings > Cookies and Settings > Analytics."""

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models
from wagtail.admin.forms import WagtailAdminModelForm
from wagtail.admin.panels import FieldPanel, MultiFieldPanel, Panel
from wagtail.contrib.settings.models import BaseSiteSetting, register_setting
from wagtail.fields import RichTextField

DEFAULT_BANNER_BODY = (
    "<p>We use some essential cookies to make this service work.</p>"
    "<p>We’d also like to use analytics cookies so we can understand how you use the service "
    "and make improvements.</p>"
)
DEFAULT_ACCEPTED_MESSAGE = (
    '<p>You’ve accepted additional cookies. You can <a href="/cookies/">change your cookie '
    "settings</a> at any time.</p>"
)
DEFAULT_REJECTED_MESSAGE = (
    '<p>You’ve rejected additional cookies. You can <a href="/cookies/">change your cookie '
    "settings</a> at any time.</p>"
)
DEFAULT_PAGE_BODY = (
    "<p>Cookies are small files saved on your phone, tablet or computer when you visit a website.</p>"
    "<p>We use cookies to make this service work and, if you agree, to collect information about "
    "how you use it.</p>"
)


class CookieStatusPanel(Panel):
    """Whether cookies are on for this site, and which modules turn them on."""

    class BoundPanel(Panel.BoundPanel):
        template_name = "wagtailadmin/cookies/status_panel.html"

        def get_context_data(self, parent_context=None):
            from govuk.cookies import modules

            context = super().get_context_data(parent_context)
            site = self.instance.site
            context["modules"] = [(module, module.is_on(site)) for module in modules()]
            context["cookies_on"] = any(on for _, on in context["modules"])
            context["show_cookies_page"] = self.instance.show_cookies_page
            return context


class CookieSettingsForm(WagtailAdminModelForm):
    """Locks "Show this site's cookies page" on while cookies are on: the banner links to it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from govuk.cookies import modules_on

        field = self.fields.get("show_cookies_page")
        if field and self.instance.site_id and modules_on(self.instance.site):
            field.disabled = True
            self.initial["show_cookies_page"] = True

    def clean(self):
        cleaned_data = super().clean()
        field = self.fields.get("show_cookies_page")
        if field and field.disabled:
            # Keep the editor's own choice for when cookies are off again.
            cleaned_data["show_cookies_page"] = self.instance.show_cookies_page
        return cleaned_data


@register_setting(icon="info-circle", order=8)
class CookieSettings(BaseSiteSetting):
    """The banner's and /cookies/' wording. Cookies are on while a module needs them."""

    base_form_class = CookieSettingsForm

    banner_heading = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Leave blank for “Cookies on” and the site name.",
    )
    banner_body = RichTextField(
        features=["bold", "link"],
        blank=True,
        default=DEFAULT_BANNER_BODY,
        help_text="Leave blank for the Design System’s wording.",
    )
    accepted_message = RichTextField(
        features=["bold", "link"],
        blank=True,
        default=DEFAULT_ACCEPTED_MESSAGE,
        help_text="Shown after Accept. Leave blank for the Design System’s wording.",
    )
    rejected_message = RichTextField(
        features=["bold", "link"],
        blank=True,
        default=DEFAULT_REJECTED_MESSAGE,
        help_text="Shown after Reject. Leave blank for the Design System’s wording.",
    )
    consent_version = models.PositiveIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        help_text="Raise it to ask everyone again, for example when the site starts using a new kind of cookie.",
    )
    show_cookies_page = models.BooleanField(
        default=True,
        verbose_name="Show this site’s cookies page at /cookies/",
        help_text=(
            "Untick if you want to publish your own cookie statement instead. Can only be unticked "
            "while cookies are off, due to this page being used for users to toggle preferences."
        ),
    )
    page_heading = models.CharField(
        max_length=255,
        blank=True,
        default="Cookies",
        verbose_name="Cookies page heading",
        help_text="The heading at the top of /cookies/. Leave blank for “Cookies”.",
    )
    page_body = RichTextField(
        features=["h2", "h3", "bold", "italic", "ol", "ul", "link"],
        blank=True,
        default=DEFAULT_PAGE_BODY,
        verbose_name="Cookies page text",
        help_text="Shown at the top of /cookies/, above the list of cookies and the settings form.",
    )

    panels = [
        CookieStatusPanel(heading="Status"),
        MultiFieldPanel(
            [
                FieldPanel("banner_heading"),
                FieldPanel("banner_body"),
                FieldPanel("accepted_message"),
                FieldPanel("rejected_message"),
            ],
            heading="Cookie banner",
        ),
        FieldPanel("consent_version"),
        MultiFieldPanel(
            [
                FieldPanel("show_cookies_page"),
                FieldPanel("page_heading"),
                FieldPanel("page_body"),
            ],
            heading="Cookies page",
        ),
    ]

    class Meta:
        verbose_name = "Cookies"
        verbose_name_plural = "Cookies"

    @property
    def banner_body_or_default(self) -> str:
        return self.banner_body or DEFAULT_BANNER_BODY

    @property
    def accepted_message_or_default(self) -> str:
        return self.accepted_message or DEFAULT_ACCEPTED_MESSAGE

    @property
    def rejected_message_or_default(self) -> str:
        return self.rejected_message or DEFAULT_REJECTED_MESSAGE


class AnalyticsSettings(BaseSiteSetting):
    """Registered in ``wagtail_hooks`` only with ``FEATURE_GOOGLE_ANALYTICS``."""

    enabled = models.BooleanField(
        default=False,
        verbose_name="Use Google Analytics",
        help_text="Turns cookies on: readers are asked before Google Analytics loads.",
    )
    measurement_id = models.CharField(
        max_length=20,
        blank=True,
        default="",
        validators=[RegexValidator(r"^G-[A-Z0-9]+$", "Enter a measurement ID in the form G-ABC123DEF4")],
        verbose_name="Measurement ID",
        help_text="From the web data stream in Google Analytics, starting G-.",
    )
    remove_search_text = models.BooleanField(
        default=False,
        verbose_name="Remove search text from addresses sent to Google",
        help_text="Takes what readers type into site and AI search (?q= and ?question=) out of the page addresses Google records.",
    )

    panels = [
        FieldPanel("enabled"),
        FieldPanel("measurement_id"),
        FieldPanel("remove_search_text"),
    ]

    class Meta:
        verbose_name = "Analytics"
        verbose_name_plural = "Analytics"

    @property
    def is_on(self) -> bool:
        return self.enabled and bool(self.measurement_id)

    def clean(self):
        super().clean()
        if self.enabled and not self.measurement_id:
            raise ValidationError({"measurement_id": "Enter a measurement ID to use Google Analytics"})
