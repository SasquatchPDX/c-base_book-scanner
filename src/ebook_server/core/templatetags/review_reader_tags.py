"""Template tags rendering the reader panel: review page (#6) and book page (#260)."""

from __future__ import annotations

from collections import Counter
from typing import Any

from django import template
from django.urls import reverse

from .. import reading
from ..models import ReviewTask
from ..review_reader import ReaderSource, book_sources, reader_sources

register = template.Library()

_UNSUPPORTED_HINTS = {
    "mobi": "Kindle/MOBI files cannot be rendered in the browser.",
    "djvu": "DjVu files cannot be rendered in the browser.",
    "cbr": "RAR comic archives are not unpacked for previews.",
    "tiff": "Browsers cannot display TIFF images.",
}


def _entry(source: ReaderSource, url_prefix: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    file_url = reverse(f"{url_prefix}-file", kwargs={**kwargs, "source_key": source.key})
    book_url = (
        reverse("library-book-detail", kwargs={"book_id": source.book_id}) + "?view=html"
        if source.book_id is not None
        else ""
    )
    return {
        "source": source,
        "kind": source.kind,
        "base_url": file_url.removesuffix("file/"),
        "download_url": f"{file_url}?download=1",
        "book_url": book_url,
        "hint": _UNSUPPORTED_HINTS.get(source.file_format.lower(), ""),
    }


@register.inclusion_tag("core/review_reader_panel.html")
def review_reader_panel(task: ReviewTask) -> dict[str, Any]:
    return {
        "entries": [
            _entry(source, "review-reader", {"task_id": task.pk}) for source in reader_sources(task)
        ],
        "empty_message": "No files are attached to this review yet.",
    }


def book_reader_entries(book_id: int, user: Any) -> list[dict[str, Any]]:
    """The book page's readable variants with the member's stored positions (#260).

    `read_label` is "Read EPUB", or "Read EPUB · Upload" when the book has several
    readable variants of one format.
    """
    sources = book_sources(book_id)
    formats = Counter(source.file_format.lower() for source in sources)
    positions = reading.positions_for(
        user, [source.variant_id for source in sources if source.variant_id is not None]
    )
    entries = []
    for source in sources:
        entry = _entry(source, "book-reader", {"book_id": book_id})
        record = positions.get(source.variant_id or 0)
        position = record.position if record is not None else None
        entry.update(
            position_url=reverse(
                "book-reader-position", kwargs={"book_id": book_id, "source_key": source.key}
            ),
            position=position or "",
            read_label=(
                f"Read {source.file_format.upper()}"
                if formats[source.file_format.lower()] == 1
                else f"Read {source.label}"
            ),
        )
        entries.append(entry)
    return entries


@register.inclusion_tag("core/review_reader_panel.html", takes_context=True)
def book_reader_panel(
    context: template.Context, entries: list[dict[str, Any]], initial: str = ""
) -> dict[str, Any]:
    """The reader panel of a book page; `initial` opens it on that variant on load."""
    keys = {entry["source"].key for entry in entries}
    return {
        "entries": entries,
        "initial_source": initial if initial in keys else "",
        "csrf_token": context.get("csrf_token", ""),
        "tracks_reading": True,
        "empty_message": "This book has no file the browser can display.",
    }
