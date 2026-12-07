"""An external entry's source as a tree of pages.

The entry's own address, then each part it lists, each followed by the pages
GOV.UK puts under it, depth first. ``harvest`` walks it fetching each page;
``extract`` walks the stored copy.
"""

from dataclasses import dataclass

# Levels below the entry's address or a listed part: a collection, its
# publications, their documents; the Service Manual, its topics, their guides.
MAX_DEPTH = 2
MAX_PAGES = 300


@dataclass(frozen=True)
class TreePage:
    url: str
    # Titles from the top of its branch down to it; empty for the entry's own page.
    path: tuple[str, ...]
    depth: int


def starts(entry) -> list[tuple[str, str | None]]:
    """``(url, title)``: the entry's own address (title None), then each listed part."""
    out = [(entry.source_url, None)] if entry.source_url else []
    for block in getattr(entry, "source_parts", None) or []:
        url = (block.value.get("url") or "").strip()
        if url:
            out.append((url, (block.value.get("title") or "").strip()))
    return out


def walk(start_pages, lookup) -> list[TreePage]:
    """``lookup(url)`` gives the stored row (with ``title`` and ``children``) or None."""
    pages: list[TreePage] = []
    seen: set[str] = set()

    def visit(url: str, path: tuple[str, ...], depth: int, part_title: str | None = None) -> None:
        if url in seen or len(pages) >= MAX_PAGES:
            return
        seen.add(url)
        row = lookup(url)
        if part_title is not None:
            path = (part_title or (row.title if row else "") or url,)
        pages.append(TreePage(url, path, depth))
        if row is None or depth >= MAX_DEPTH:
            return
        for child in row.children or []:
            if child.get("url"):
                visit(child["url"], path + ((child.get("title") or "").strip() or child["url"],), depth + 1)

    for url, title in start_pages:
        visit(url, (), 0, part_title=title)
    return pages


def stored_rows() -> dict:
    from govuk.models import HarvestedSource

    return {row.url: row for row in HarvestedSource.objects.only("url", "title", "children", "fetched_at")}


def entry_tree(entry, rows: dict | None = None) -> list[TreePage]:
    rows = stored_rows() if rows is None else rows
    return walk(starts(entry), rows.get)
