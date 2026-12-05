"""Book-page reader, reading positions and the "Continue reading" shelf (#260)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ebook_server.core import reading, review_reader
from ebook_server.core.models import (
    Book,
    FileVariant,
    ReadingPosition,
    StorageLocation,
    UserRole,
    get_or_create_profile,
)
from tests.test_review_reader import _epub_bytes, _variant


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    root = tmp_path / "book-reader"
    root.mkdir()
    return root


@pytest.fixture
def location(storage_root: Path) -> StorageLocation:
    return StorageLocation.objects.create(
        identifier="book-reader-test",
        backend=StorageLocation.BackendType.LOCAL,
        base_path=str(storage_root),
    )


def _client(username: str, *, role: str = UserRole.NORMAL_USER) -> Client:
    client = Client()
    client.force_login(get_or_create_profile(username, role=role).user)
    return client


def _user(username: str) -> Any:
    return get_or_create_profile(username).user


def _post_position(client: Client, book: Book, variant: FileVariant, **body: Any) -> Any:
    return client.post(
        f"/library/books/{book.pk}/reader/v{variant.pk}/position/",
        data=json.dumps(body),
        content_type="application/json",
    )


def _started(user: Any, variant: FileVariant, *, position: int, total: int, ago: int = 0) -> None:
    ReadingPosition.objects.create(
        user=user,
        variant=variant,
        position=position,
        total=total,
        seconds_read=reading.min_seconds(),
        last_read_at=timezone.now() - timedelta(minutes=ago),
    )


# --- sources --------------------------------------------------------------------------------


@pytest.mark.django_db
def test_book_sources_are_the_books_readable_complete_variants(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Readable")
    epub = _variant(book, location, storage_root, "epub", _epub_bytes("<p>x</p>"))
    _variant(book, location, storage_root, "mobi", b"BOOKMOBI")
    pending = _variant(book, location, storage_root, "txt", b"later")
    pending.processing_state = FileVariant.ProcessingState.QUEUED
    pending.save()
    other = Book.objects.create(title="Other")
    other_txt = _variant(other, location, storage_root, "txt", b"other")

    sources = review_reader.book_sources(book.pk)

    assert [source.key for source in sources] == [f"v{epub.pk}"]
    assert review_reader.find_book_source(book.pk, f"v{other_txt.pk}") is None
    assert review_reader.find_book_source(book.pk, f"v{pending.pk}") is None
    assert review_reader.find_book_source(book.pk, "import") is None


# --- book page -----------------------------------------------------------------------------


@pytest.mark.django_db
def test_book_page_offers_read_buttons_and_the_panel_with_stored_positions(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Page Book")
    epub = _variant(book, location, storage_root, "epub", _epub_bytes("<p>x</p>"))
    mobi = _variant(book, location, storage_root, "mobi", b"BOOKMOBI")
    ReadingPosition.objects.create(
        user=_user("page-reader"), variant=epub, position=4, total=9, seconds_read=10
    )

    response = _client("page-reader").get(f"/library/books/{book.pk}/?view=html&read=v{epub.pk}")

    html = response.content.decode()
    assert response.status_code == 200
    assert f'data-reader-open="v{epub.pk}">Read EPUB</button>' in html
    assert f'data-reader-open="v{mobi.pk}"' not in html
    assert "data-track-reading" in html
    assert f'data-initial-source="v{epub.pk}"' in html
    assert f'data-position-url="/library/books/{book.pk}/reader/v{epub.pk}/position/"' in html
    assert 'data-position="4"' in html
    assert f'data-base-url="/library/books/{book.pk}/reader/v{epub.pk}/"' in html


@pytest.mark.django_db
def test_book_page_labels_repeated_formats_and_ignores_unknown_deep_links(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Two PDFs")
    first = _variant(book, location, storage_root, "txt", b"one")
    second = FileVariant.objects.create(
        book=book,
        format="txt",
        mime_type="text/plain",
        original_filename="second.txt",
        storage_location=location,
        storage_identifier="second.txt",
        size_bytes=3,
        sha256="b" * 64,
        source_type=FileVariant.SourceType.CONVERTED,
        processing_state=FileVariant.ProcessingState.COMPLETE,
    )
    (storage_root / "second.txt").write_bytes(b"two")

    html = (
        _client("labels").get(f"/library/books/{book.pk}/?view=html&read=v999999").content.decode()
    )

    assert f'data-reader-open="v{first.pk}">Read TXT · Upload</button>' in html
    assert f'data-reader-open="v{second.pk}">Read TXT · Converted</button>' in html
    assert "data-initial-source" not in html


@pytest.mark.django_db
def test_book_without_readable_files_has_no_reader(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Kindle only")
    _variant(book, location, storage_root, "mobi", b"BOOKMOBI")

    html = _client("no-reader").get(f"/library/books/{book.pk}/?view=html").content.decode()

    assert "data-review-reader" not in html
    assert "data-reader-open" not in html


# --- reader endpoints ------------------------------------------------------------------------


@pytest.mark.django_db
def test_book_reader_endpoints_serve_only_the_books_own_variants(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Served")
    txt = _variant(book, location, storage_root, "txt", b"Once upon a time")
    epub = _variant(book, location, storage_root, "epub", _epub_bytes("<p>Chapter</p>"))
    other = Book.objects.create(title="Elsewhere")
    other_txt = _variant(other, location, storage_root, "txt", b"secret")
    client = _client("endpoint-reader")
    base = f"/library/books/{book.pk}/reader"

    text = client.get(f"{base}/v{txt.pk}/text/?page=1")
    parts = client.get(f"{base}/v{epub.pk}/parts/")
    document = client.get(f"{base}/v{epub.pk}/document/?part=1")
    file = client.get(f"{base}/v{txt.pk}/file/")

    assert text.json()["text"] == "Once upon a time"
    assert len(parts.json()["parts"]) == 2
    assert document.status_code == 200
    assert "Chapter" in document.content.decode()
    assert b"".join(file.streaming_content) == b"Once upon a time"  # type: ignore[attr-defined]
    assert client.get(f"{base}/v{other_txt.pk}/text/?page=1").status_code == 404
    assert client.get(f"/library/books/999999/reader/v{txt.pk}/file/").status_code == 404
    assert client.get(f"{base}/import/file/").status_code == 404


@pytest.mark.django_db
def test_book_reader_requires_an_active_member(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Members only")
    txt = _variant(book, location, storage_root, "txt", b"text")
    url = f"/library/books/{book.pk}/reader/v{txt.pk}/text/?page=1"
    banned = get_or_create_profile("banned-reader")
    banned.is_disabled = True
    banned.save()
    banned_client = Client()
    banned_client.force_login(banned.user)

    assert Client().get(url).status_code in {302, 401, 403}
    assert banned_client.get(url).status_code == 403
    assert _post_position(banned_client, book, txt, position=1, total=1, seconds=1).status_code in {
        302,
        403,
    }
    assert not ReadingPosition.objects.exists()


@pytest.mark.django_db
def test_changed_referenced_file_is_refused(location: StorageLocation, storage_root: Path) -> None:
    book = Book.objects.create(title="Referenced")
    txt = _variant(book, location, storage_root, "txt", b"original")
    location.read_only = True
    location.save()
    (storage_root / txt.storage_identifier).write_bytes(b"changed and longer")

    response = _client("referenced-reader").get(
        f"/library/books/{book.pk}/reader/v{txt.pk}/text/?page=1"
    )

    assert response.status_code == 409


# --- positions ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_position_round_trip_is_private_to_the_member(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Private")
    txt = _variant(book, location, storage_root, "txt", b"text")
    alice = _client("alice-reader")
    url = f"/library/books/{book.pk}/reader/v{txt.pk}/position/"

    saved = _post_position(alice, book, txt, position=3, total=8, seconds=20)

    assert saved.json() == {"position": 3, "total": 8, "seconds_read": 20}
    assert alice.get(url).json()["position"] == 3
    assert _client("bob-reader").get(url).json() == {
        "position": None,
        "total": None,
        "seconds_read": 0,
    }
    assert alice.delete(url).status_code == 200
    assert not ReadingPosition.objects.exists()


@pytest.mark.django_db
def test_position_is_clamped_and_reading_time_capped(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Clamped")
    txt = _variant(book, location, storage_root, "txt", b"text")
    client = _client("clamp-reader")

    first = _post_position(client, book, txt, position=50, total=10, seconds=100_000).json()
    # An immediate second report cannot claim more than the time since the first one.
    second = _post_position(client, book, txt, position=-4, total=10, seconds=100).json()

    assert first == {"position": 10, "total": 10, "seconds_read": reading.MAX_SECONDS_PER_REPORT}
    assert second["position"] == 1
    assert second["seconds_read"] <= reading.MAX_SECONDS_PER_REPORT + 6


@pytest.mark.django_db
def test_position_rejects_non_integers(location: StorageLocation, storage_root: Path) -> None:
    book = Book.objects.create(title="Bad body")
    txt = _variant(book, location, storage_root, "txt", b"text")
    client = _client("bad-body-reader")

    assert _post_position(client, book, txt, position="2", total=3, seconds=1).status_code == 400
    assert _post_position(client, book, txt, position=True, total=3, seconds=1).status_code == 400
    assert _post_position(client, book, txt, position=2, total=3).status_code == 400


@pytest.mark.django_db
def test_position_for_unreadable_variant_is_404(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Mobi")
    mobi = _variant(book, location, storage_root, "mobi", b"BOOKMOBI")

    response = _post_position(_client("mobi-reader"), book, mobi, position=1, total=1, seconds=1)

    assert response.status_code == 404


# --- Continue reading shelf ----------------------------------------------------------------


@pytest.mark.django_db
def test_continue_reading_shelf_shows_started_books_most_recent_first(
    location: StorageLocation, storage_root: Path, settings: Any
) -> None:
    settings.BOOK_SCANNER_READING_MIN_SECONDS = 300
    user = _user("shelf-reader")
    older = Book.objects.create(title="Older Read")
    newer = Book.objects.create(title="Newer Read")
    barely = Book.objects.create(title="Barely Opened")
    older_pdf = _variant(older, location, storage_root, "pdf", b"%PDF-1.4")
    newer_epub = _variant(newer, location, storage_root, "epub", _epub_bytes("<p>x</p>"))
    newer_txt = _variant(newer, location, storage_root, "txt", b"also")
    barely_txt = _variant(barely, location, storage_root, "txt", b"short")
    _started(user, older_pdf, position=112, total=340, ago=60)
    _started(user, newer_epub, position=4, total=23, ago=5)
    _started(user, newer_txt, position=1, total=2, ago=30)  # same book: one card
    ReadingPosition.objects.create(
        user=user, variant=barely_txt, position=1, total=1, seconds_read=299
    )
    _started(_user("someone-else"), barely_txt, position=1, total=1)

    html = _client("shelf-reader").get("/library/?view=html").content.decode()

    assert "Continue reading" in html
    shelf = html[
        html.index("Continue reading") : html.index("</section>", html.index("Continue reading"))
    ]
    assert shelf.index("Newer Read") < shelf.index("Older Read")
    assert "Barely Opened" not in shelf
    assert shelf.count('class="shelf-card"') == 2
    assert "EPUB · Chapter 4 of 23" in shelf
    assert "PDF · p. 112 / 340" in shelf
    assert f"/library/books/{newer.pk}/?view=html&amp;read=v{newer_epub.pk}" in shelf
    assert 'value="33"' in shelf  # 112 / 340


@pytest.mark.django_db
def test_continue_reading_shelf_is_hidden_when_empty_and_per_member(
    location: StorageLocation, storage_root: Path
) -> None:
    book = Book.objects.create(title="Someone Elses Book")
    txt = _variant(book, location, storage_root, "txt", b"text")
    _started(_user("first-member"), txt, position=1, total=2)

    assert "Continue reading" in _client("first-member").get("/library/?view=html").content.decode()
    assert (
        "Continue reading"
        not in _client("second-member").get("/library/?view=html").content.decode()
    )


@pytest.mark.django_db
def test_continue_reading_skips_variants_the_library_no_longer_serves(
    location: StorageLocation, storage_root: Path
) -> None:
    user = _user("gone-reader")
    book = Book.objects.create(title="Withdrawn Variant")
    txt = _variant(book, location, storage_root, "txt", b"text")
    _started(user, txt, position=1, total=2)
    txt.processing_state = FileVariant.ProcessingState.FAILED
    txt.save()

    assert reading.started_books(user, limit=12) == []


@pytest.mark.django_db
def test_remove_from_continue_reading_forgets_the_books_positions(
    location: StorageLocation, storage_root: Path
) -> None:
    user = _user("forget-reader")
    book = Book.objects.create(title="Done With It")
    keep = Book.objects.create(title="Still Reading")
    _started(user, _variant(book, location, storage_root, "txt", b"a"), position=1, total=2)
    _started(user, _variant(book, location, storage_root, "pdf", b"%PDF"), position=1, total=2)
    _started(user, _variant(keep, location, storage_root, "txt", b"b"), position=1, total=2)
    other = _user("forget-other")
    _started(other, FileVariant.objects.filter(book=book).first(), position=1, total=2)  # type: ignore[arg-type]

    response = _client("forget-reader").post(f"/library/books/{book.pk}/reading/forget/")

    assert response.status_code == 302
    assert list(
        ReadingPosition.objects.filter(user=user).values_list("variant__book_id", flat=True)
    ) == [keep.pk]
    assert ReadingPosition.objects.filter(user=other).count() == 1


@pytest.mark.django_db
def test_continue_reading_query_count_does_not_grow_with_the_shelf(
    location: StorageLocation, storage_root: Path
) -> None:
    user = _user("query-reader")

    def shelf_queries() -> int:
        with CaptureQueriesContext(connection) as queries:
            from ebook_server.core.library_views import _continue_reading

            entries = _continue_reading(user)
        assert entries
        return len(queries)

    book = Book.objects.create(title="Book 0")
    _started(user, _variant(book, location, storage_root, "txt", b"0"), position=1, total=2)
    one = shelf_queries()
    for index in range(1, 8):
        book = Book.objects.create(title=f"Book {index}")
        _started(user, _variant(book, location, storage_root, "txt", b"x"), position=1, total=2)

    assert shelf_queries() == one


@pytest.mark.django_db
def test_progress_text_by_kind() -> None:
    def entry(kind: str, position: int, total: int) -> reading.StartedBook:
        return reading.StartedBook(1, 1, "x", kind, position, total, None)

    assert entry("pdf", 3, 9).progress_text == "p. 3 / 9"
    assert entry("document", 2, 5).progress_text == "Chapter 2 of 5"
    assert entry("text", 1, 4).progress_text == "Page 1 of 4"
    assert entry("images", 7, 20).progress_text == "Page 7 of 20"
    assert entry("pdf", 3, 0).progress_text == "Started"
    assert entry("pdf", 3, 9).percent == 33
