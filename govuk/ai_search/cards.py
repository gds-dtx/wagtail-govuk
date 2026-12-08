"""Search hits as cards, one per catalogue entry (its parts fold onto it).

``source_documents``/``source_sections`` on each card feed the summary and evaluation.
"""

from urllib.parse import urlsplit

from wagtail.models import Page

from govuk.catalogue import presentation
from govuk.catalogue.colours import SITE_PAGE_COLOUR, colour_class
from govuk.content_index.chunking import HEADING_SEPARATOR
from govuk.content_index.extract import entry_for
from govuk.models import IndexedDocument, entry_page_models

from .scope import describe

MAX_CARDS = 6
# Shown under "more matches", and never summarised.
MAX_MORE_CARDS = 6


def _local(url: str) -> str:
    """A site address as a path, so it works on whichever host is serving."""
    parts = urlsplit(url)
    return parts.path + (f"#{parts.fragment}" if parts.fragment else "")


def _elsewhere(hit, section) -> bool:
    """Whether ``section`` is on another site: a page of an external entry's source."""
    return section is not None and urlsplit(section.url).netloc not in ("", urlsplit(hit.url).netloc)


def _part_line(section) -> dict:
    """A section on a part's page as that page, when its link cannot go to the heading."""
    path = section.heading_path.split(HEADING_SEPARATOR)
    if "#" not in section.url and section.page_title in path:
        path = path[: path.index(section.page_title) + 1]
    return {"title": HEADING_SEPARATOR.join(path), "url": section.url}


def _section_line(hit) -> dict | None:
    if hit.section is None or not hit.section.heading_path:
        return None
    if _elsewhere(hit, hit.section):
        return _part_line(hit.section)
    return {"title": hit.section.heading_path, "url": _local(hit.section.url)}


def _entry_card(entry, page, hit, request, vocab) -> dict:
    card = presentation.card(presentation.EntryView.from_page(entry, request), vocab)
    scope = getattr(entry, "scope", None)
    card["applies_to"] = describe(scope.label if scope else "", getattr(entry, "owner_organisation", ""))
    if page is not entry:
        card["section"] = {"title": page.title, "url": page.get_url(request) or ""}
    elif not card["external"]:
        card["section"] = _section_line(hit)
    else:
        # Its card links to its source, where our sections have no anchors; its parts' pages are worth a link.
        part = next((s for s in (hit.section, *hit.other_sections) if _elsewhere(hit, s) and s.heading_path), None)
        if part is not None:
            card["section"] = _part_line(part)
    return card


def _other_card(document, page, hit, request) -> dict:
    url = page.get_url(request) if page is not None else _local(hit.url)
    kind_label = "" if document.kind == IndexedDocument.Kind.PAGE else document.get_kind_display()
    published = page if page is not None else document.role if document.role_id else document.skill
    return {
        "title": document.title,
        "url": url or _local(hit.url),
        "external": False,
        "source_name": "",
        "description": document.description or hit.snippet,
        "type": document.type_label or kind_label,
        "colour_class": colour_class(SITE_PAGE_COLOUR),
        "updated": presentation.publication(published),
        "primary": False,
        "withdrawn": False,
        "section": _section_line(hit),
    }


def cards_for(hits, request, *, limit: int = MAX_CARDS) -> list[dict]:
    """Up to ``limit`` cards for ``hits``, best first."""
    page_ids = [hit.document.page_id for hit in hits if hit.document.page_id]
    pages = {page.pk: page for page in Page.objects.filter(pk__in=page_ids).specific()}
    entry_models = entry_page_models()
    vocab = None
    cards: list[dict] = []
    seen: dict[tuple, dict] = {}
    for hit in hits:
        document = hit.document
        page = pages.get(document.page_id) if document.page_id else None
        entry = None
        if page is not None:
            entry = page if isinstance(page, entry_models) else entry_for(page)
        key = ("entry", entry.pk) if entry is not None else ("document", document.pk)
        if key in seen:
            seen[key]["source_documents"].append(document.pk)
            seen[key]["source_sections"].extend(hit.section_ids)
            continue
        if len(cards) >= limit:
            continue  # still folding later parts onto the cards there are
        if entry is not None:
            if vocab is None:
                vocab = presentation.vocabularies()
            card = _entry_card(entry, page, hit, request, vocab)
        else:
            card = _other_card(document, page, hit, request)
        card["source_documents"] = [document.pk]
        card["source_sections"] = list(hit.section_ids)
        seen[key] = card
        cards.append(card)
    return cards
