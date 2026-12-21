import re
from datetime import date

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils.text import slugify
from wagtail.admin.admin_url_finder import AdminURLFinder
from wagtail.models import Site

from govuk.models import (
    ContentPage,
    CustomiseSettings,
    FrameworkContentPage,
    FrameworkMainPage,
    FrameworkSkillsPage,
    GovukChangelogEntry,
    GovukRole,
    GovukSkill,
    SidebarNavigationItem,
    SidebarSettings,
    further_resources_group,
    role_navigation_groups,
)
from govuk.tests.helpers import feature_flags, make_framework_main_page, role_url


@override_settings(FEATURE_FLAGS=feature_flags(skills=True))
class RolePageLayoutTests(TestCase):
    """The role page follows the Capability Framework's layout."""

    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        self.root_page = self.site.root_page.specific

        self.data_visualisation = GovukSkill.objects.create(
            title="Data visualisation",
            working_points=[{"type": "point", "value": "Presents data clearly."}],
        )

        self.data_analyst = GovukRole.objects.create(
            title="Data analyst",
            family="Data",
            body="<p>A data analyst collects, manages and shares data.</p>",
            levels=[
                {
                    "type": "level",
                    "value": {
                        "title": "Associate data analyst",
                        "description": "<p>An associate supports data analysis.</p>",
                        "skills": [
                            {"skill": self.data_visualisation.pk, "level": "working"}
                        ],
                    },
                },
                {
                    "type": "level",
                    "value": {
                        "title": "Senior data analyst",
                        "description": "<p>A senior leads data analysis.</p>",
                        "skills": [
                            {
                                "skill": self.data_visualisation.pk,
                                "level": "practitioner",
                            }
                        ],
                    },
                },
            ],
        )
        self.business_architect = GovukRole.objects.create(
            title="Business architect",
            family="Architecture",
            body="<p>A business architect designs business capability.</p>",
            levels=[
                {
                    "type": "level",
                    "value": {
                        "title": "Lead business architect",
                        "skills": [
                            {"skill": self.data_visualisation.pk, "level": "expert"}
                        ],
                    },
                }
            ],
        )

        GovukChangelogEntry.objects.create(
            date=date(2020, 1, 7),
            role=self.data_analyst,
            note="<p>First published.</p>",
        )
        GovukChangelogEntry.objects.create(
            date=date(2025, 8, 29),
            role=self.data_analyst,
            note="<p>The data analyst role has been updated.</p>",
        )

        self.main_page = make_framework_main_page(self.root_page)
        self.data_analyst_url = role_url(self.main_page, self.data_analyst)
        self.business_architect_url = role_url(
            self.main_page, self.business_architect
        )

    def _add_framework_children(self, *titles) -> list[FrameworkContentPage]:
        pages = []
        for title in titles:
            page = self.main_page.add_child(
                instance=FrameworkContentPage(title=title, slug=slugify(title), body="")
            )
            page.save_revision().publish()
            pages.append(page)
        return pages

    def _add_skills_page(self, parent) -> FrameworkSkillsPage:
        skills = parent.add_child(
            instance=FrameworkSkillsPage(title="Skills A to Z", slug="skills")
        )
        skills.save_revision().publish()
        return skills

    def test_headings_carry_the_frameworks_anchors(self):
        response = self.client.get(self.data_analyst_url)

        self.assertContains(
            response,
            '<h2 class="govuk-heading-l" id="what-a-data-analyst-does">'
            "What a data analyst does</h2>",
            html=True,
        )
        self.assertContains(
            response,
            '<h2 class="govuk-heading-l" id="role-levels">Data analyst role levels</h2>',
            html=True,
        )
        self.assertContains(
            response,
            '<h3 class="govuk-heading-m role-level-header" id="associate-data-analyst">'
            "1. Associate data analyst</h3>",
            html=True,
        )
        self.assertContains(
            response,
            '<h2 class="govuk-heading-m" id="update-history">Updates</h2>',
            html=True,
        )

    def test_the_role_levels_heading_is_followed_by_the_frameworks_intro(self):
        response = self.client.get(self.data_analyst_url)

        self.assertContains(
            response,
            "There are 2 data analyst role levels, from associate data analyst "
            "to senior data analyst.",
        )
        self.assertContains(
            response,
            "The typical responsibilities and skills for each role level are "
            "described in the sections below.",
        )

    def test_the_intro_reads_as_one_where_there_is_a_single_role_level(self):
        response = self.client.get(self.business_architect_url)

        self.assertContains(response, "There is one business architect role level.")
        self.assertContains(
            response,
            "The typical responsibilities and skills for this role level are "
            "described below.",
        )

    def test_a_role_levels_skills_link_to_their_definitions(self):
        skills = self._add_skills_page(self.root_page)

        response = self.client.get(self.data_analyst_url)

        self.assertContains(
            response,
            f'<a href="{skills.url}#data-visualisation" class="govuk-link skill-name">'
            "Data visualisation</a>",
            html=True,
        )

    def test_a_skill_name_stays_plain_text_without_a_skills_page_to_link_to(self):
        response = self.client.get(self.data_analyst_url)

        self.assertNotContains(response, "skill-name")
        self.assertContains(response, "Data visualisation")

    def test_the_browser_title_is_the_roles_not_the_service_name(self):
        """The role is served on the framework main page's route, so "self" in
        the template is the main page, whose title is the whole service name.
        Every role shared one tab title until the template said otherwise."""
        self.site.site_name = "Capability Framework"
        self.site.save()

        response = self.client.get(self.data_analyst_url)

        html = response.content.decode()
        title = " ".join(html.split("<title>", 1)[1].split("</title>", 1)[0].split())
        self.assertEqual(title, "Data analyst - Capability Framework")

    def test_the_title_uses_the_standard_heading_rather_than_the_site_hero(self):
        response = self.client.get(self.data_analyst_url)

        self.assertContains(
            response, '<h1 class="govuk-heading-xl">Data analyst</h1>', html=True
        )
        self.assertNotContains(response, "hero__title")

    def test_contents_list_links_to_every_section_and_role_level(self):
        response = self.client.get(self.data_analyst_url)

        self.assertContains(response, 'href="#what-a-data-analyst-does"')
        self.assertContains(response, 'href="#role-levels"')
        self.assertContains(response, "1. Associate data analyst</a>")
        self.assertContains(response, "2. Senior data analyst</a>")
        self.assertContains(response, 'href="#related-roles"')
        # The framework offers Updates as a jump link, not a contents entry.
        self.assertContains(response, "See all updates")

    def test_side_navigation_groups_every_role_by_family(self):
        groups = role_navigation_groups(current_role_slug=self.data_analyst.slug)

        self.assertEqual(
            [group["title"] for group in groups],
            ["Architecture roles", "Data roles"],
        )
        self.assertEqual(
            groups[1]["items"],
            [
                {
                    "title": "Data analyst",
                    "url": self.data_analyst_url,
                    "is_current": True,
                }
            ],
        )
        self.assertFalse(groups[0]["items"][0]["is_current"])

    def test_side_navigation_renders_with_the_current_role_marked(self):
        response = self.client.get(self.data_analyst_url)

        self.assertContains(response, 'aria-label="Data roles"')
        self.assertContains(response, "role-nav__item--active")
        self.assertContains(response, 'aria-current="page"')

    def test_below_tablet_the_sidebar_links_are_in_the_service_navigation_menu(self):
        html = self.client.get(self.data_analyst_url).content.decode()

        sidebar = re.search(r'<div class="role-nav">(.*?)</div>', html, re.S)
        menu = re.search(
            r'<ul class="govuk-service-navigation__list" id="navigation">(.*?)</nav>',
            html,
            re.S,
        )
        self.assertIsNotNone(sidebar)
        self.assertIsNotNone(menu)

        def links(fragment):
            return re.findall(r'href="([^"]+)"\s*(aria-current="page")?', fragment)

        role_links = [
            link for link in links(menu.group(1)) if link in links(sidebar.group(1))
        ]
        self.assertEqual(role_links, links(sidebar.group(1)))
        self.assertIn((self.data_analyst_url, 'aria-current="page"'), role_links)
        self.assertIn('<span class="app-role-nav-menu__title"', menu.group(1))

    def test_the_sidebar_links_alone_make_a_menu_for_phones_only(self):
        customise = CustomiseSettings.for_site(self.site)
        customise.sign_in_location = "hidden"
        customise.save()

        response = self.client.get(self.data_analyst_url)

        self.assertContains(response, "govuk-service-navigation__toggle")
        self.assertContains(response, "app-service-navigation__wrapper--mobile-only")

    def test_the_navigation_closes_with_the_pages_about_the_framework(self):
        """The framework main page's own children, after the role families."""
        skills = self._add_skills_page(self.main_page)

        groups = role_navigation_groups(current_role_slug=self.data_analyst.slug)

        self.assertEqual(groups[-1]["title"], "Further resources")
        self.assertEqual(
            groups[-1]["items"],
            [{"title": "Skills A to Z", "url": skills.url, "is_current": False}],
        )

    def test_further_resources_keeps_the_order_the_editors_chose(self):
        self._add_framework_children("Roadmap", "Job grades")

        group = further_resources_group()

        self.assertEqual([item["title"] for item in group["items"]], ["Roadmap", "Job grades"])

    def test_further_resources_marks_the_page_being_looked_at(self):
        (page,) = self._add_framework_children("Roadmap")

        group = further_resources_group(current_page_id=page.pk)

        self.assertTrue(group["items"][0]["is_current"])

    def test_a_plain_content_page_under_the_main_page_stays_out_of_the_sidebar(self):
        """Privacy and cookie pages sit under the framework home page too; the page type keeps them off the menu."""
        for title, slug in (("Privacy notice", "privacy"), ("Cookies", "cookie-statement")):
            page = self.main_page.add_child(instance=ContentPage(title=title, slug=slug))
            page.save_revision().publish()
        self._add_framework_children("Roadmap")

        group = further_resources_group()

        self.assertEqual([item["title"] for item in group["items"]], ["Roadmap"])

    def test_a_plain_content_page_can_be_made_under_the_main_page(self):
        """Otherwise a site whose home page is the framework's has nowhere to
        put a page that is not about the framework."""
        self.assertTrue(ContentPage.can_create_at(self.main_page))
        self.assertIn(ContentPage, FrameworkMainPage.allowed_subpage_models())
        self.assertTrue(FrameworkContentPage.can_create_at(self.main_page))

    def test_the_sidebar_reads_the_settings_of_the_site_being_served(self):
        """Two sites on one instance each get their own sidebar settings."""
        (guidance,) = self._add_framework_children("Guidance")
        other_root = self.root_page.add_child(instance=ContentPage(title="Other", slug="other"))
        other_root.save_revision().publish()
        other_site = Site.objects.create(
            hostname="other.example.gov.uk", port=80, root_page=other_root
        )
        # The rollback at the end of the test deletes the site without the
        # signal that clears Wagtail's cached site root paths.
        self.addCleanup(Site.clear_site_root_paths_cache)
        setting = SidebarSettings.objects.create(site=other_site)
        SidebarNavigationItem.objects.create(
            setting=setting, page=guidance, visible=False, sort_order=0
        )

        on_the_default_site = further_resources_group(
            request=RequestFactory().get("/", HTTP_HOST=self.site.hostname)
        )
        on_the_other_site = further_resources_group(
            request=RequestFactory().get("/", HTTP_HOST="other.example.gov.uk")
        )

        self.assertEqual([item["title"] for item in on_the_default_site["items"]], ["Guidance"])
        self.assertIsNone(on_the_other_site)

    def test_further_resources_is_left_out_when_there_is_nothing_in_it(self):
        self.assertIsNone(further_resources_group())
        self.assertEqual(
            [group["title"] for group in role_navigation_groups()],
            ["Architecture roles", "Data roles"],
        )

    def test_further_resources_does_not_cost_a_query_per_page(self):
        """It runs on every page the navigation appears on. The framework
        content pages beside the roles are the main page's own children."""
        self._add_framework_children("page 0")
        with CaptureQueriesContext(connection) as with_one:
            further_resources_group()
        self._add_framework_children(*(f"more {index}" for index in range(6)))
        with CaptureQueriesContext(connection) as with_seven:
            further_resources_group()

        # A fixed cost whatever the number of pages: finding the framework main
        # page, one query for its framework children, the default site and the
        # Sidebar settings that order them, and the default site and its
        # wording, which names the group headings.
        self.assertEqual(len(with_seven), len(with_one))
        self.assertLessEqual(len(with_one), 6)

    def test_the_navigation_costs_the_same_whatever_the_number_of_roles(self):
        """It runs on every role page of the framework, listing every role, and
        the roles come from the snippets in one query however many there are."""
        with CaptureQueriesContext(connection) as with_two_roles:
            role_navigation_groups()

        for index in range(6):
            GovukRole.objects.create(title=f"Extra role {index}", family="Data")

        with CaptureQueriesContext(connection) as with_eight_roles:
            role_navigation_groups()

        self.assertEqual(len(with_eight_roles), len(with_two_roles))

    def test_draft_pages_stay_out_of_further_resources(self):
        draft = self.main_page.add_child(
            instance=FrameworkContentPage(
                title="Not ready", slug="not-ready", body="", live=False
            )
        )
        draft.save()

        self.assertIsNone(further_resources_group())

    def test_a_page_hidden_in_sidebar_settings_is_left_out(self):
        shown, hidden = self._add_framework_children("Shown", "Hidden")

        # The list is the menu, so both pages are listed and one is unticked.
        # Unticking keeps the row and its place while hiding the page.
        setting = SidebarSettings.objects.create(site=self.site)
        SidebarNavigationItem.objects.create(setting=setting, page=shown, visible=True, sort_order=0)
        SidebarNavigationItem.objects.create(setting=setting, page=hidden, visible=False, sort_order=1)

        group = further_resources_group()

        self.assertEqual([item["title"] for item in group["items"]], ["Shown"])

    def test_a_skills_page_hidden_in_sidebar_settings_is_left_out(self):
        skills = self._add_skills_page(self.main_page)

        setting = SidebarSettings.objects.create(site=self.site)
        SidebarNavigationItem.objects.create(setting=setting, page=skills, visible=False, sort_order=0)

        self.assertIsNone(further_resources_group())

    def test_sidebar_settings_set_the_order_and_leave_out_what_is_not_listed(self):
        """Once any page is listed, the list is the menu: unlisted pages are not appended."""
        self._add_framework_children("Alpha", "Beta", "Gamma")

        setting = SidebarSettings.objects.create(site=self.site)
        SidebarNavigationItem.objects.create(setting=setting, page=FrameworkContentPage.objects.get(slug="gamma"), sort_order=0)
        SidebarNavigationItem.objects.create(setting=setting, page=FrameworkContentPage.objects.get(slug="beta"), sort_order=1)

        group = further_resources_group()

        self.assertEqual([item["title"] for item in group["items"]], ["Gamma", "Beta"])

    def test_an_unconfigured_sidebar_shows_every_framework_child(self):
        """A site nobody has configured yet still has a full menu, with no
        Sidebar settings at all or with an empty list."""
        self._add_framework_children("Alpha", "Beta", "Gamma")

        for configured in ("no settings", "an empty list"):
            with self.subTest(configured=configured):
                if configured == "an empty list":
                    SidebarSettings.objects.create(site=self.site)

                group = further_resources_group()

                self.assertEqual(
                    [item["title"] for item in group["items"]], ["Alpha", "Beta", "Gamma"]
                )

    def test_roles_without_a_family_are_left_out_of_the_navigation(self):
        GovukRole.objects.create(title="Unfamilied role")

        titles = [
            item["title"]
            for group in role_navigation_groups()
            for item in group["items"]
        ]

        self.assertNotIn("Unfamilied role", titles)

    def test_a_role_page_carries_a_breadcrumb_for_narrow_screens(self):
        """It stands in for the side navigation, which a narrow screen hides."""
        response = self.client.get(self.data_analyst_url)

        self.assertContains(response, "app-breadcrumbs--mobile-only")
        self.assertContains(
            response,
            '<a class="govuk-breadcrumbs__link" href="/">Home</a>',
            html=True,
        )
        self.assertContains(
            response,
            '<a class="govuk-breadcrumbs__link" href="/#data-roles">Data roles</a>',
            html=True,
        )
        self.assertContains(
            response,
            '<li class="govuk-breadcrumbs__list-item" aria-current="page">Data analyst</li>',
            html=True,
        )

    def test_the_breadcrumb_sits_outside_the_banner_landmark(self):
        """The Design System puts it between the header and the main content."""
        response = self.client.get(self.data_analyst_url)
        body = response.content.decode()

        self.assertLess(body.index("</header>"), body.index("govuk-breadcrumbs"))
        self.assertLess(body.index("govuk-breadcrumbs"), body.index('id="main-content"'))

    def test_the_breadcrumb_leaves_out_a_family_it_cannot_point_at(self):
        """A role with no family has no family heading to send a reader back to,
        so its breadcrumb drops the middle crumb and still names the role."""
        homeless = GovukRole.objects.create(
            title="Every role",
            body="<p>A role with no family.</p>",
            levels=[
                {
                    "type": "level",
                    "value": {"title": "Every role", "skills": []},
                }
            ],
        )

        response = self.client.get(role_url(self.main_page, homeless))

        self.assertContains(response, "govuk-breadcrumbs")
        self.assertNotContains(response, ">Data roles</a>")
        self.assertContains(
            response,
            '<li class="govuk-breadcrumbs__list-item" aria-current="page">Every role</li>',
            html=True,
        )

    def test_each_role_route_carries_the_frameworks_bare_anchors(self):
        """Each role is served on its own route now, so the anchors are the
        framework's own ids with no per-role suffix; two roles served from the
        same framework carry the same bare ids on their separate pages."""
        analyst = self.client.get(self.data_analyst_url)
        architect = self.client.get(self.business_architect_url)

        for response in (analyst, architect):
            self.assertContains(response, 'id="role-levels"')
            self.assertNotContains(response, 'id="role-levels-')

        self.assertContains(analyst, 'id="what-a-data-analyst-does"')
        self.assertContains(analyst, 'id="associate-data-analyst"')
        self.assertNotContains(analyst, 'id="associate-data-analyst-data-analyst"')
        self.assertContains(
            architect, 'id="what-a-business-architect-does"'
        )


@override_settings(FEATURE_FLAGS=feature_flags(skills=True))
class RoleLeadParagraphTests(TestCase):
    """The one sentence the framework prints under a role's heading."""

    def setUp(self):
        self.site = Site.objects.get(is_default_site=True)
        self.root_page = self.site.root_page.specific
        self.main_page = make_framework_main_page(self.root_page)

    def _lead_for(self, title: str, *, is_scs: bool = False) -> str:
        role = GovukRole.objects.create(
            title=title,
            family="Data",
            body=f"<p>What {title} does.</p>",
            is_senior_civil_service=is_scs,
            levels=(
                []
                if is_scs
                else [
                    {
                        "type": "level",
                        "value": {"title": f"Senior {title.lower()}", "skills": []},
                    }
                ]
            ),
        )
        return self.client.get(role_url(self.main_page, role)).content.decode()

    def test_the_lead_sentence_names_the_role_as_the_framework_writes_it(self):
        for title, is_scs, expected, unexpected in (
            (
                "Business architect",
                False,
                "Find out what a business architect in government does and the "
                "skills you need to do the role at each level.",
                None,
            ),
            # A Senior Civil Service role has no levels to send a reader to.
            (
                "Chief technology officer",
                True,
                "Find out what a chief technology officer in the Senior Civil "
                "Service does and the skills you need to do the role.",
                None,
            ),
            # An acronym opening a title is not lowered with the first word: the
            # heading a line above keeps the capitals.
            (
                "IT service manager",
                False,
                "what an IT service manager in government does",
                "what an it service manager",
            ),
            # A "u" sounded as "you" takes "a", as the framework writes it.
            ("User researcher", False, "what a user researcher in government does", None),
            (
                "Development operations (DevOps) engineer",
                False,
                "what a development operations (DevOps) engineer in government does",
                None,
            ),
        ):
            with self.subTest(title=title):
                content = self._lead_for(title, is_scs=is_scs)

                self.assertIn(expected, content)
                if unexpected:
                    self.assertNotIn(unexpected, content)

    def test_the_heading_takes_the_same_article_as_the_sentence_below_it(self):
        """They sit one line apart, so "What a enterprise architect does" above
        "Find out what an enterprise architect" reads as a mistake in both."""
        content = self._lead_for("Enterprise architect")

        self.assertIn("What an enterprise architect does", content)
        self.assertNotIn("What a enterprise architect does", content)

    def test_the_contents_entry_reads_the_way_the_heading_it_points_at_does(self):
        content = self._lead_for("IT service manager")

        self.assertEqual(content.count("What an IT service manager does"), 2)



@override_settings(FEATURE_FLAGS=feature_flags(skills=True))
class RolePageEditLinkTests(TestCase):
    def setUp(self):
        root_page = Site.objects.get(is_default_site=True).root_page.specific
        self.main_page = make_framework_main_page(root_page)
        self.role = GovukRole.objects.create(title="Data analyst", family="Data")

    def _edit_links(self, user, url):
        self.client.force_login(user)
        html = self.client.get(url).content.decode()
        self.assertIn('href="/admin/">Admin<', html)
        return re.findall(r'href="([^"]+)">Edit this page<', html)

    def test_a_role_page_links_to_the_role_and_the_main_page_to_itself(self):
        user = get_user_model().objects.create_superuser("admin", password="password")

        self.assertEqual(
            self._edit_links(user, role_url(self.main_page, self.role)),
            [AdminURLFinder(user).get_edit_url(self.role)],
        )
        self.assertEqual(
            self._edit_links(user, self.main_page.url),
            [f"/admin/pages/{self.main_page.id}/edit/"],
        )

    def test_no_link_without_permission_to_edit_roles(self):
        user = get_user_model().objects.create_user("viewer", password="password")
        group = Group.objects.create(name="Admin only")
        group.permissions.add(Permission.objects.get(codename="access_admin"))
        user.groups.add(group)

        self.assertEqual(self._edit_links(user, role_url(self.main_page, self.role)), [])
