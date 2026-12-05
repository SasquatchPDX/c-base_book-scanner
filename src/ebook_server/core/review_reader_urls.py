"""Routes of the reader panel: a review task's files (#6) and a book's variants (#260)."""

from __future__ import annotations

from django.urls import URLPattern, path

from . import reading_views, review_reader_views

_ENDPOINTS = (
    ("file/", review_reader_views.reader_file, "file"),
    ("text/", review_reader_views.reader_text, "text"),
    ("parts/", review_reader_views.reader_parts, "parts"),
    ("document/", review_reader_views.reader_document, "document"),
    ("pages/<int:page>/", review_reader_views.reader_page_image, "page-image"),
)


def _routes(prefix: str, name_prefix: str) -> list[URLPattern]:
    return [
        path(f"{prefix}{route}", view, name=f"{name_prefix}-{name}")
        for route, view, name in _ENDPOINTS
    ]


urlpatterns = [
    *_routes("reviews/<int:task_id>/reader/<slug:source_key>/", "review-reader"),
    *_routes("library/books/<int:book_id>/reader/<slug:source_key>/", "book-reader"),
    path(
        "library/books/<int:book_id>/reader/<slug:source_key>/position/",
        reading_views.reading_position,
        name="book-reader-position",
    ),
    path(
        "library/books/<int:book_id>/reading/forget/",
        reading_views.forget_reading,
        name="book-reading-forget",
    ),
]
