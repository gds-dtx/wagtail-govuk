"""A source page's text as Markdown: GOV.UK via its Content API, GitHub's README, else ``<main>``.

From GOV.UK, also the pages it puts under the page (HTML attachments, a
collection's documents, the Service Manual's topics and guides), for
``harvest`` to fetch in turn.

Not the rich text converter, which expects Wagtail's flat tag set, not arbitrary HTML.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from .fetch import HTML_ACCEPT, FetchError, Response, fetch

GOVUK_HOST = "www.gov.uk"
GOVUK_ROOT = "https://www.gov.uk"
GOVUK_API = "https://www.gov.uk/api/content"
# "Report (PDF)", "Report - PDF", "Report (HTML)": one document in two formats.
_FORMAT_SUFFIX = re.compile(r"\s*(?:\(\s*(?:pdf|html)\s*\)|[-–]\s*(?:pdf|html))\s*$", re.IGNORECASE)
# Less than this usually means the page is drawn by JavaScript.
# Bump when a change alters what a page is read as (sections, children), so
# pages that have not changed are read again instead of answering 304.
HARVEST_VERSION = 1
MIN_TEXT_CHARS = 200
MAX_MARKDOWN_CHARS = 200_000
# Pseudo-status for a robots.txt refusal.
ROBOTS_REFUSAL = 999

_DROP_TAGS = (
    "script", "style", "noscript", "template", "svg", "iframe", "form", "button", "nav",
    "header", "footer", "aside", "select", "input", "textarea", "dialog", "canvas",
    "video", "audio", "picture", "img", "object", "embed", "link", "meta",
)
# GOV.UK Design System furniture that sits inside <main> on many sites.
_DROP_CLASSES = (
    "govuk-skip-link", "govuk-breadcrumbs", "govuk-back-link", "govuk-cookie-banner",
    "govuk-phase-banner", "govuk-visually-hidden", "gem-c-contextual-sidebar",
    "gem-c-print-link", "gem-c-single-page-notification-button",
)
_BLOCK_TAGS = {
    "address", "article", "blockquote", "center", "dd", "details", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li",
    "main", "ol", "p", "pre", "section", "summary", "table", "ul",
}


class SourceSkipped(Exception):
    """Not https, or not HTML."""


class NoText(Exception):
    """Read, but no text worth indexing."""


class NotModified(Exception):
    """The source answered 304."""


@dataclass
class SourceText:
    """``sections`` are ``{url, title, markdown}``: a page's own text has no title, a guide's parts do.

    ``children`` are ``{url, title}``: pages GOV.UK puts under this one, to be fetched in turn.
    """

    title: str
    sections: list[dict]
    fetched_url: str
    children: list[dict] = field(default_factory=list)
    etag: str = ""
    last_modified: str = ""
    updated_at: datetime | None = None

    @property
    def markdown(self) -> str:
        return sections_markdown(self.sections)


def sections_markdown(sections: list[dict]) -> str:
    return "\n\n".join(
        "\n\n".join(item for item in (f"## {section['title']}" if section.get("title") else "", section["markdown"]) if item)
        for section in sections
    )


def read_source(url: str, *, fetcher=None, robots=None, etag: str = "", last_modified: str = "") -> SourceText:
    """Raises ``FetchError``, ``SourceSkipped``, ``NoText`` or ``NotModified``."""
    fetcher = fetcher or fetch
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise SourceSkipped("Only https addresses are fetched.")
    host = (parts.hostname or "").lower()
    target = GOVUK_API + (parts.path.rstrip("/") or "/") if host == GOVUK_HOST else url
    if robots is not None and not robots.allows(target):
        raise FetchError("The site's robots.txt does not allow it.", status=ROBOTS_REFUSAL)
    response = fetcher(
        target,
        accept="application/json" if host == GOVUK_HOST else HTML_ACCEPT,
        etag=etag,
        last_modified=last_modified,
    )
    if response.status == 304:
        raise NotModified()
    if host == GOVUK_HOST:
        text = _govuk_content(response, url)
    else:
        text = _html_page(response, readme=host == "github.com")
    text.etag = response.headers.get("etag", "")
    text.last_modified = response.headers.get("last-modified", "")
    for section in text.sections:
        if len(section["markdown"]) > MAX_MARKDOWN_CHARS:
            section["markdown"] = section["markdown"][:MAX_MARKDOWN_CHARS].rsplit("\n", 1)[0].rstrip()
    return text



# -- GOV.UK --------------------------------------------------------------------------


def _govuk_content(response: Response, url: str) -> SourceText:
    try:
        data = json.loads(response.body)
    except ValueError as exc:
        raise FetchError("GOV.UK's Content API did not answer with JSON.") from exc
    details = data.get("details") or {}
    links = data.get("links") or {}
    own = []
    body = _govuk_html(details.get("body"))
    if body:
        own.append(html_markdown(body, GOVUK_ROOT)[1])
    for collection in details.get("collections") or []:
        # e.g. the Service Toolkit: links to other sites, not followed.
        head = [f"## {collection['title']}"] if collection.get("title") else []
        if collection.get("description"):
            head.append(collection["description"])
        links_list = "\n".join(_govuk_link(link, link.get("url", "")) for link in collection.get("links") or [])
        own.append("\n\n".join(head + ([links_list] if links_list else [])))
    attachments = [item for item in details.get("attachments") or [] if item.get("title")]
    html_attachments = [item for item in attachments if item.get("attachment_type") == "html" and item.get("url")]
    in_html = {_document_key(item["title"]) for item in html_attachments}
    # Files, such as PDFs, are not read: list those with no HTML copy.
    files = [item for item in attachments if item not in html_attachments and _document_key(item["title"]) not in in_html]
    if files:
        own.append("## Documents\n\n" + "\n".join(_govuk_link(item, item.get("url", "")) for item in files))

    markdown = "\n\n".join(item for item in own if item.strip())
    sections = [{"url": url, "title": "", "markdown": markdown}] if markdown else []
    for number, part in enumerate(details.get("parts") or []):
        # A guide's first part is served at the guide's own address.
        part_body = _govuk_html(part.get("body"))
        heading = (part.get("title") or "").strip()
        text = html_markdown(part_body, GOVUK_ROOT)[1] if part_body else ""
        slug = (part.get("slug") or "").strip("/")
        if heading or text:
            part_url = f"{url.rstrip('/')}/{slug}" if number and slug else url
            sections.append({"url": part_url, "title": heading, "markdown": text})

    children = [
        {"url": urljoin(GOVUK_ROOT, item["url"]), "title": _without_format(item["title"])}
        for item in html_attachments
    ]
    # A collection's documents and a Service Manual topic's guides, in their groups' order.
    children += _govuk_children(links.get("documents"), _group_ids(details.get("collection_groups"), "documents"))
    children += _govuk_children(links.get("linked_items"), _group_ids(details.get("groups"), "content_ids"))
    # The API's order is not the page's (e.g. the Service Standard's points), so sort by title.
    children += sorted(_govuk_children(links.get("children")), key=_natural_title)
    unique, seen = [], {url}
    for child in children:
        if child["url"] not in seen:
            seen.add(child["url"])
            unique.append(child)
    children = unique

    description = (data.get("description") or "").strip()
    if description and sum(len(section["markdown"]) for section in sections) < MIN_TEXT_CHARS:
        if sections and not sections[0]["title"]:
            sections[0]["markdown"] = f"{description}\n\n{sections[0]['markdown']}"
        else:
            sections.insert(0, {"url": url, "title": "", "markdown": description})
    if not children and sum(len(section["markdown"]) for section in sections) < MIN_TEXT_CHARS:
        raise NoText("GOV.UK holds no text for this page.")
    return SourceText(
        title=(data.get("title") or "").strip(),
        sections=sections,
        fetched_url=url,
        children=children,
        updated_at=_iso_datetime(data.get("public_updated_at")),
    )


def _group_ids(groups, key: str) -> list[str]:
    return [content_id for group in groups or [] for content_id in group.get(key) or []]


def _govuk_children(items, order=()) -> list[dict]:
    """Linked pages as ``{url, title}``, those named in ``order`` first and in that order."""
    position = {content_id: number for number, content_id in enumerate(order)}
    items = [item for item in items or [] if item.get("base_path") and (item.get("title") or "").strip()]
    items.sort(key=lambda item: position.get(item.get("content_id"), len(position)))
    return [{"url": urljoin(GOVUK_ROOT, item["base_path"]), "title": item["title"].strip()} for item in items]


def _without_format(title: str) -> str:
    return re.sub(r"\s+", " ", _FORMAT_SUFFIX.sub("", title)).strip()


def _document_key(title: str) -> str:
    """The same for a document's HTML and PDF copies."""
    return _without_format(title).casefold()


def _natural_title(item: dict) -> list:
    """Natural sort key, so "2." sorts before "10."."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", item["title"])]


def _govuk_html(body) -> str:
    """A Content API body is HTML or a list of renderings, one of them HTML."""
    if isinstance(body, str):
        return body
    for rendering in body or []:
        if isinstance(rendering, dict) and rendering.get("content_type") == "text/html":
            return rendering.get("content") or ""
    return ""


def _govuk_link(item: dict, href: str) -> str:
    title = (item.get("title") or "").strip()
    line = f"- [{title}]({urljoin('https://www.gov.uk', href)})" if href else f"- {title}"
    description = (item.get("description") or "").strip()
    return f"{line}: {description}" if description else line


def _iso_datetime(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


# -- any page ------------------------------------------------------------------------


def _html_page(response: Response, *, readme: bool = False) -> SourceText:
    if response.content_type not in ("text/html", "application/xhtml+xml", ""):
        raise SourceSkipped(f"It is not a web page ({response.content_type}).")
    soup = BeautifulSoup(response.body, "html.parser")
    page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    node = (
        (soup.select_one("article.markdown-body") if readme else None)
        or soup.find("main")
        or soup.find(attrs={"role": "main"})
        or soup.find(id="main-content")
        or soup.body
    )
    if node is None:
        raise NoText("The page has no content.")
    title, markdown = html_markdown(node, response.url)
    if len(markdown) < MIN_TEXT_CHARS:
        raise NoText("The page has almost no text. It may be drawn by JavaScript.")
    return SourceText(
        title=title or page_title,
        sections=[{"url": response.url, "title": "", "markdown": markdown}],
        fetched_url=response.url,
    )


def html_markdown(html, base_url: str) -> tuple[str, str]:
    """``html`` as Markdown, with its first h1 returned as the title rather than kept in the body."""
    node = BeautifulSoup(html, "html.parser") if isinstance(html, str) else html
    for tag in node.find_all(_DROP_TAGS):
        tag.decompose()
    for tag in node.find_all(True):
        if tag.decomposed:
            continue
        classes = tag.get("class") or []
        if (
            tag.get("hidden") is not None
            or tag.get("aria-hidden") == "true"
            or any(name in classes for name in _DROP_CLASSES)
        ):
            tag.decompose()
    converter = _Converter(base_url)
    blocks = converter.blocks(node)
    return converter.title, "\n\n".join(block for block in blocks if block.strip())


class _Converter:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self.title = ""

    def blocks(self, node) -> list[str]:
        out: list[str] = []
        inline: list = []

        def flush():
            text = self.inline_text(inline)
            if text:
                out.append(text)
            inline.clear()

        for child in node.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString) or (isinstance(child, Tag) and child.name not in _BLOCK_TAGS):
                inline.append(child)
                continue
            flush()
            out.extend(self.block(child))
        flush()
        return out

    def block(self, tag: Tag) -> list[str]:
        name = tag.name
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = self.inline_text(tag.children)
            if not text:
                return []
            if name == "h1" and not self.title:
                self.title = text
                return []
            level = min(max(int(name[1]), 2), 4)
            return ["#" * level + " " + text]
        if name in ("ul", "ol"):
            text = self.list(tag, 0)
            return [text] if text else []
        if name == "table":
            text = self.table(tag)
            return [text] if text else []
        if name == "pre":
            code = tag.get_text().strip("\n")
            return [f"```\n{code}\n```"] if code.strip() else []
        if name == "blockquote":
            inner = "\n\n".join(self.blocks(tag))
            return ["\n".join(f"> {line}" if line else ">" for line in inner.splitlines())] if inner else []
        if name == "hr":
            return ["---"]
        if name == "dl":
            lines = []
            for item in tag.find_all(["dt", "dd"], recursive=False):
                text = self.inline_text(item.children)
                if text:
                    lines.append(f"**{text}**" if item.name == "dt" else text)
            return ["\n\n".join(lines)] if lines else []
        if name == "summary":
            text = self.inline_text(tag.children)
            return [f"**{text}**"] if text else []
        if name == "p":
            text = self.inline_text(tag.children)
            return [text] if text else []
        return self.blocks(tag)

    def list(self, tag: Tag, depth: int) -> str:
        lines = []
        items = tag.find_all("li", recursive=False)
        for number, item in enumerate(items, start=1):
            nested = [child for child in item.children if isinstance(child, Tag) and child.name in ("ul", "ol")]
            text = self.inline_text(child for child in item.children if child not in nested)
            marker = f"{number}." if tag.name == "ol" else "-"
            if text:
                lines.append("  " * depth + f"{marker} {text}")
            for child in nested:
                nested_text = self.list(child, depth + 1)
                if nested_text:
                    lines.append(nested_text)
        return "\n".join(lines)

    def table(self, tag: Tag) -> str:
        rows = []
        for row in tag.find_all("tr"):
            cells = [self.inline_text(cell.children).replace("|", "\\|") for cell in row.find_all(["th", "td"])]
            if any(cells):
                rows.append(cells)
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        rows = [row + [""] * (width - len(row)) for row in rows]
        lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
        lines += ["| " + " | ".join(row) + " |" for row in rows[1:]]
        return "\n".join(lines)

    def inline_text(self, nodes) -> str:
        return re.sub(r"[ \t]+", " ", "".join(self._inline(node) for node in nodes)).strip()

    def _inline(self, node) -> str:
        if isinstance(node, Comment):
            return ""
        if isinstance(node, NavigableString):
            return re.sub(r"\s+", " ", str(node))
        if not isinstance(node, Tag):
            return ""
        if node.name == "br":
            return " "
        if node.name in _BLOCK_TAGS:
            # e.g. a list in a table cell: flatten to one line.
            return " " + " ".join(self.blocks(node)).replace("\n", " ") + " "
        inner = "".join(self._inline(child) for child in node.children)
        stripped = inner.strip()
        if not stripped:
            return inner
        if node.name in ("strong", "b"):
            return f"**{stripped}**"
        if node.name in ("em", "i"):
            return f"_{stripped}_"
        if node.name in ("code", "kbd", "samp"):
            return f"`{node.get_text()}`"
        if node.name == "a":
            href = (node.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:")):
                return f"[{stripped}]({urljoin(self.base_url, href)})"
        return inner
