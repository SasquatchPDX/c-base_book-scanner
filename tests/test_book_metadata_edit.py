from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from ebook_server.core.models import (
    Book,
    BookMetadataProvenance,
    Genre,
    get_or_create_profile,
)

pytestmark = pytest.mark.django_db


def _edit_url(book: Book) -> str:
    return reverse("library-book-metadata-edit", args=[book.pk])


def _description(client: Client, book: Book) -> dict[str, Any]:
    form = client.get(_edit_url(book)).context["form"]
    return {"title": book.title, "revision": form.initial["revision"]}


def test_member_edits_and_reverts_metadata_with_attribution() -> None:
    book = Book.objects.create(title="Old title")
    genre = Genre.objects.create(name="Urban fantasy")
    member = get_or_create_profile("book-metadata-member")
    client = Client()
    client.force_login(member.user)
    detail = client.get(reverse("library-book-detail", args=[book.pk]) + "?view=html")
    assert b"Edit metadata" in detail.content
    data = {
        **_description(client, book),
        "title": "Corrected title",
        "authors": "Jane Doe\nRoe, Alex",
        "isbn": "978-0-441-17271-9",
        "publisher": "Example Press",
        "language": "en",
        "description": "A member checked the original title page.",
        "genres": [genre.pk],
    }
    assert client.post(_edit_url(book), data).status_code == 302
    book.refresh_from_db()
    assert book.title == "Corrected title"
    assert set(book.authors.values_list("full_name", flat=True)) == {"Jane Doe", "Roe, Alex"}
    assert book.genres.get() == genre
    assert book.genres_curated_by == member.user
    assert book.identifiers.filter(value="9780441172719").exists()
    changes = book.metadata_provenance.order_by("pk")
    assert set(changes.values_list("field", flat=True)) == {
        "title",
        "authors",
        "isbn",
        "publisher",
        "language",
        "description",
        "genres",
    }
    assert (
        changes.filter(
            user=member.user,
            source=BookMetadataProvenance.Source.REVIEWER,
            action=BookMetadataProvenance.Action.SET,
        ).count()
        == 7
    )
    title = changes.get(field="title")
    assert (title.previous_value, title.value) == ("Old title", "Corrected title")

    history_url = reverse("library-book-metadata-history", args=[book.pk])
    history = client.get(history_url)
    assert b"Old title" in history.content and b"Corrected title" in history.content
    assert b"book-metadata-member" in history.content and b"Urban fantasy" in history.content
    revert_url = reverse("library-book-metadata-revert", args=[book.pk, title.pk])
    token = history.context["revision"]
    assert client.post(revert_url, {"revision": token}).status_code == 302
    book.refresh_from_db()
    assert book.title == "Old title"
    reversal = changes.filter(field="title").last()
    assert reversal is not None
    assert reversal.details["reverts"] == title.pk
    assert (reversal.previous_value, reversal.value, reversal.user) == (
        "Corrected title",
        "Old title",
        member.user,
    )
    assert client.post(revert_url, {"revision": token}).status_code == 409


def test_stale_edit_and_isbn_collision_leave_book_unchanged() -> None:
    book = Book.objects.create(title="Original")
    other = Book.objects.create(title="Other")
    other.identifiers.create(kind="isbn13", value="9780441172719", normalized_value="9780441172719")
    client = Client()
    client.force_login(get_or_create_profile("metadata-contributor").user)
    stale = _description(client, book)
    Book.objects.filter(pk=book.pk).update(title="Concurrent edit")
    response = client.post(_edit_url(book), {**stale, "title": "Old form"})
    assert response.status_code == 409

    book.refresh_from_db()
    fresh = _description(client, book)
    response = client.post(
        _edit_url(book),
        {**fresh, "isbn": "9780441172719", "title": "Partial write"},
    )
    assert response.status_code == 400
    assert b"already assigned" in response.content
    book.refresh_from_db()
    assert book.title == "Concurrent edit"
    assert not book.metadata_provenance.exists()


def test_book_metadata_routes_require_an_active_profile() -> None:
    book = Book.objects.create(title="Example")
    user = get_user_model().objects.create_user("outside-membership")
    client = Client()
    client.force_login(user)
    assert client.get(_edit_url(book)).status_code == 403
    assert client.get(reverse("library-book-metadata-history", args=[book.pk])).status_code == 403
    assert (
        client.post(reverse("library-book-metadata-revert", args=[book.pk, 1])).status_code == 403
    )
