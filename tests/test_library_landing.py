"""Search-first landing page, facet links, author A-Z index (#28 phases 2-3).

These run on SQLite through the portable fallback backend; the same views on
the PostgreSQL backend are covered by `tests/integration/test_search_postgres.py`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from html import unescape
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ebook_server.core import search
from ebook_server.core.models import (
    AppUserProfile,
    Author,
    Book,
    Category,
    CoverImage,
    FileVariant,
    Genre,
    StorageLocation,
    get_or_create_profile,
)

HTML = {"Accept": "text/html"}


@pytest.fixture(autouse=True)
def _clean_cache() -> Iterator[None]:
    cache.clear()
    search._pending.book_ids.clear()
    yield
    search._pending.book_ids.clear()
    cache.clear()


def _client(username: str = "landing-reader") -> tuple[Client, AppUserProfile]:
    profile = get_or_create_profile(username)
    client = Client()
    client.force_login(profile.user)
    return client, profile


def _location() -> StorageLocation:
    location, _ = StorageLocation.objects.get_or_create(
        identifier="default",
        defaults={"backend": StorageLocation.BackendType.LOCAL, "base_path": "default"},
    )
    return location


def _variant(book: Book, fmt: str) -> FileVariant:
    return FileVariant.objects.create(
        book=book,
        format=fmt,
        mime_type="application/octet-stream",
        original_filename=f"{book.pk}.{fmt}",
        storage_location=_location(),
        storage_identifier=f"books/{book.pk}.{fmt}",
        size_bytes=1,
        sha256=f"{book.pk:064x}",
        source_type=FileVariant.SourceType.UPLOAD,
        processing_state=FileVariant.ProcessingState.COMPLETE,
    )


def _cover(book: Book) -> CoverImage:
    cover = CoverImage.objects.create(
        book=book,
        position=CoverImage.CoverPosition.FRONT,
        storage_location=_location(),
        storage_identifier=f"books/{book.pk}/cover.jpg",
        mime_type="image/jpeg",
        size_bytes=1,
        sha256=f"{book.pk:064x}",
    )
    book.front_cover = cover
    book.save(update_fields=["front_cover"])
    return cover


def _library() -> dict[str, Any]:
    """Nine books across languages, formats, decades, genres and categories."""
    now = timezone.now()
    ada = Author.objects.create(full_name="Ada Lovelace")
    bob = Author.objects.create(full_name="Bob Byte")
    cyd = Author.objects.create(full_name="Cyd Charisse")
    Author.objects.create(full_name="Orphan Author")  # no books: never listed
    fantasy = Genre.objects.get_or_create(name="Fantasy")[0]  # seeded by 0027
    manual = Genre.objects.get_or_create(name="Manual")[0]
    computing = Category.objects.create(name="Computing")
    rows = [
        ("Analytical Engines", "en", 1843, [ada], [manual], [computing], ["epub", "pdf"], True),
        ("Bits and Bytes", "en", 1995, [bob], [manual], [computing], ["epub"], False),
        ("Charming Dances", "de", 1952, [cyd], [], [], ["pdf"], True),
        ("Dragons of Code", "en", 1998, [ada, bob], [fantasy], [computing], ["epub"], False),
        ("Elfen und Bytes", "de", 1991, [bob], [fantasy], [], ["mobi"], False),
        ("Fables", "fr", None, [], [fantasy], [], [], False),
        ("Gears", "de", 1847, [ada], [], [], ["epub"], True),
        ("Hello Machines", "fr", 1999, [bob, cyd], [manual], [computing], ["pdf"], False),
        ("Isolated", "en", 2001, [], [], [], [], False),
    ]
    books = []
    for index, (title, language, year, authors, genres, categories, formats, cover) in enumerate(
        rows
    ):
        book = Book.objects.create(title=title, language=language, publication_year=year)
        Book.objects.filter(pk=book.pk).update(created_at=now - timedelta(hours=len(rows) - index))
        book.authors.set(authors)
        book.genres.set(genres)
        book.categories.set(categories)
        for fmt in formats:
            _variant(book, fmt)
        if cover:
            _cover(book)
        books.append(book)
    return {
        "books": books,
        "ada": ada,
        "bob": bob,
        "cyd": cyd,
        "fantasy": fantasy,
        "manual": manual,
        "computing": computing,
    }


def _titles(client: Client, query: str) -> list[str]:
    response = client.get(f"/library/books/?{query}")
    assert response.status_code == 200, query
    return [item["title"] for item in response.json()["items"]]


def _facet_hrefs(page: str) -> dict[str, str]:
    """Facet link label -> query string, from the landing page sidebar."""
    sidebar = page.split('class="facet-sidebar"', 1)[1]
    return {
        unescape(label): unescape(href).split("?", 1)[1]
        for href, label in re.findall(r'<li><a href="([^"]+)">([^<]+)</a>', sidebar)
    }


# ------------------------------------------------------------------ landing


@pytest.mark.django_db
def test_landing_page_is_search_first_with_shelves_facets_and_author_index() -> None:
    data = _library()
    client, _profile = _client()

    page = client.get("/library/", headers=HTML).content.decode()

    assert 'role="search"' in page
    assert 'name="q"' in page and 'action="/library/books/"' in page
    assert "Recently added" in page
    # Books with a front cover first, newest first (Gears, Charming Dances,
    # Analytical Engines); the newest books without a cover fill the rest (#267).
    recent = page.split('id="shelf-recently-added"', 1)[1].split("</section>", 1)[0]
    order = [
        "Gears",
        "Charming Dances",
        "Analytical",
        "Isolated",
        "Hello Machines",
        "Fables",
        "Elfen und Bytes",
        "Dragons of Code",
        "Bits and Bytes",
    ]
    assert [recent.index(title) for title in order] == sorted(
        recent.index(title) for title in order
    )
    # "New in <language>" skips the most common language (en: 4 books). No French
    # book has a cover, so that shelf shows the French books with placeholders.
    assert "New in DE" in page and "New in FR" in page and "New in EN" not in page
    german = page.split('id="shelf-new-in-de"', 1)[1].split("</section>", 1)[0]
    assert german.index("Gears") < german.index("Charming Dances") < german.index("Elfen")
    french = page.split('id="shelf-new-in-fr"', 1)[1].split("</section>", 1)[0]
    assert french.index("Hello Machines") < french.index("Fables")
    assert "cover-placeholder" in french
    assert "Authors A–Z" in page and "/library/authors/?view=html&amp;letter=M" in page

    hrefs = _facet_hrefs(page)
    assert parse_qs(hrefs["EPUB"]) == {"view": ["html"], "format": ["epub"]}
    assert parse_qs(hrefs["Fantasy"])["genre_id"] == [str(data["fantasy"].pk)]
    # Categories are not offered in the landing sidebar.
    assert "Computing" not in hrefs
    assert parse_qs(hrefs["Bob Byte"])["author_id"] == [str(data["bob"].pk)]
    assert parse_qs(hrefs["1990s"])["decade"] == ["1990"]
    assert parse_qs(hrefs["With cover"])["has_cover"] == ["1"]
    assert parse_qs(hrefs["Without cover"])["has_cover"] == ["0"]
    # Counts are shown next to each link.
    assert re.search(r">EPUB</a> <span class=\"facet-count\"[^>]*>4</span>", page)
    assert re.search(r">1990s</a> <span class=\"facet-count\"[^>]*>4</span>", page)


@pytest.mark.django_db
def test_every_landing_facet_link_lists_exactly_the_counted_books() -> None:
    _library()
    client, _profile = _client()
    page = client.get("/library/", headers=HTML).content.decode()
    counts = {
        unescape(label): int(count)
        for label, count in re.findall(
            r'<li><a href="[^"]+">([^<]+)</a> <span class="facet-count"[^>]*>(\d+)</span>', page
        )
    }

    hrefs = _facet_hrefs(page)
    assert len(hrefs) >= 15
    for label, query in hrefs.items():
        params = {key: values[0] for key, values in parse_qs(query).items() if key != "view"}
        response = client.get("/library/books/", {**params, "page_size": "100"})
        assert response.status_code == 200, label
        assert response.json()["count"] == counts[label], label


@pytest.mark.django_db
def test_facet_counts_api_returns_keys_and_matches_brute_force() -> None:
    data = _library()
    client, _profile = _client()

    payload = client.get(
        "/library/books/", {"facets": "author,genre,has_cover,decade", "language": "en"}
    ).json()

    english = Book.objects.filter(language="en")
    authors = payload["facets"]["author"]
    assert {item["value"]: item["count"] for item in authors} == {
        "Ada Lovelace": 2,
        "Bob Byte": 2,
    }
    assert {item["key"] for item in authors} == {str(data["ada"].pk), str(data["bob"].pk)}
    assert {item["value"]: item["count"] for item in payload["facets"]["has_cover"]} == {
        "true": english.filter(front_cover__isnull=False).count(),
        "false": english.filter(front_cover__isnull=True).count(),
    }
    assert {item["value"]: item["count"] for item in payload["facets"]["decade"]} == {
        "1840": 1,
        "1990": 2,
        "2000": 1,
    }


@pytest.mark.django_db
def test_exact_filters_combine_and_reject_garbage() -> None:
    data = _library()
    client, _profile = _client()

    assert _titles(client, f"author_id={data['bob'].pk}&language=de") == ["Elfen und Bytes"]
    assert _titles(client, f"genre_id={data['manual'].pk}&sort=title") == [
        "Analytical Engines",
        "Bits and Bytes",
        "Hello Machines",
    ]
    assert _titles(client, "decade=1840&sort=title") == ["Analytical Engines", "Gears"]
    assert _titles(client, "decade=1990s&has_cover=1") == []
    assert _titles(client, "has_cover=yes&sort=title") == [
        "Analytical Engines",
        "Charming Dances",
        "Gears",
    ]
    # Unparseable values are ignored rather than failing the page.
    assert len(_titles(client, "author_id=abc&decade=x&has_cover=maybe")) == 9


@pytest.mark.django_db
def test_browse_list_shows_removable_filter_chips_and_keeps_exact_filters() -> None:
    data = _library()
    client, _profile = _client()

    page = client.get(
        "/library/books/",
        {"view": "html", "author_id": data["ada"].pk, "format": "epub"},
        headers=HTML,
    ).content.decode()

    assert "Author: Ada Lovelace" in page
    assert "Format: EPUB" in page
    # The remove link's name is generic, so it never repeats a book title or author.
    removal = re.search(
        r'Author: Ada Lovelace <a href="([^"]+)" aria-label="Remove author filter"', page
    )
    assert removal is not None
    assert "author_id" not in unescape(removal.group(1))
    # The search form keeps the exact filters as hidden inputs.
    assert f'name="author_id" value="{data["ada"].pk}"' in page


@pytest.mark.django_db
def test_empty_library_landing_hides_facets_and_invites_uploads() -> None:
    client, _profile = _client()

    page = client.get("/library/", headers=HTML).content.decode()

    assert "The collection is empty" in page
    assert "facet-sidebar" not in page


@pytest.mark.django_db
def test_library_without_any_cover_still_shows_its_books_on_the_shelves() -> None:
    """#267: covers missing or still being extracted never empty the start page."""
    for index in range(3):
        Book.objects.create(title=f"Coverless {index}", language="en")
    client, _profile = _client()

    page = client.get("/library/", headers=HTML).content.decode()

    assert "The collection is empty" not in page
    recent = page.split('id="shelf-recently-added"', 1)[1].split("</section>", 1)[0]
    assert all(f"Coverless {index}" in recent for index in range(3))
    assert recent.count("cover-placeholder") == 3


@pytest.mark.django_db
def test_covers_first_fills_a_shelf_up_to_its_size() -> None:
    now = timezone.now()
    created = []
    for index in range(5):
        book = Book.objects.create(title=f"Book {index}")
        Book.objects.filter(pk=book.pk).update(created_at=now - timedelta(hours=10 - index))
        created.append(book)
    _cover(created[0])
    _cover(created[2])

    ids = search.newest_book_ids(limit=4, covers_first=True)

    assert ids == [created[2].pk, created[0].pk, created[4].pk, created[3].pk]
    assert search.newest_book_ids(limit=4) == [book.pk for book in reversed(created)][:4]


@pytest.mark.django_db
def test_landing_page_query_count_does_not_grow_with_shelf_contents() -> None:
    _library()
    client, _profile = _client()
    client.get("/library/", headers=HTML)  # fills the five-minute facet cache

    with CaptureQueriesContext(connection) as small:
        client.get("/library/", headers=HTML)
    for index in range(20):
        book = Book.objects.create(title=f"More {index}", language="de")
        book.authors.add(Author.objects.get_or_create(full_name=f"More Author {index}")[0])
        _cover(book)
    with CaptureQueriesContext(connection) as large:
        client.get("/library/", headers=HTML)

    assert len(small) == len(large)
    assert len(large) <= 10


# ------------------------------------------------------------- author index


def _author_page(client: Client, **params: Any) -> dict[str, Any]:
    response = client.get("/library/authors/", params)
    assert response.status_code == 200
    payload: dict[str, Any] = response.json()
    return payload


@pytest.mark.django_db
def test_author_index_walks_every_author_with_books_in_name_order() -> None:
    for index in range(23):
        author = Author.objects.create(full_name=f"Author {index:02d}")
        for copy in range(index % 3 + 1):
            Book.objects.create(title=f"Book {index}-{copy}").authors.add(author)
    Author.objects.create(full_name="Author 99 (no books)")
    client, _profile = _client()

    seen: list[str] = []
    payload = _author_page(client, page_size=5)
    while True:
        seen += [item["name"] for item in payload["items"]]
        if not payload["next_cursor"]:
            break
        payload = _author_page(client, page_size=5, cursor=payload["next_cursor"])

    assert seen == [f"Author {index:02d}" for index in range(23)]
    assert payload["items"][-1]["book_count"] == 22 % 3 + 1

    # Previous from the last page returns the page before it.
    previous = _author_page(client, page_size=5, cursor=payload["previous_cursor"])
    assert [item["name"] for item in previous["items"]] == [
        f"Author {index:02d}" for index in range(15, 20)
    ]


def _author_names(payload: dict[str, Any]) -> list[str]:
    return [item["name"] for item in payload["items"]]


def _with_book(*names: str) -> None:
    for name in names:
        Book.objects.create(title=f"Book by {name}").authors.add(
            Author.objects.create(full_name=name)
        )


def _walk(client: Client, **params: Any) -> list[str]:
    names: list[str] = []
    payload = _author_page(client, **params)
    while True:
        names += _author_names(payload)
        if not payload["next_cursor"]:
            return names
        payload = _author_page(client, **params, cursor=payload["next_cursor"])


@pytest.mark.django_db
def test_author_index_letter_filters_and_cursor_tampering() -> None:
    _with_book("Anna Alpha", "Berta Beta", "Moritz Mu", "Mia Muller", "Max Mustermann")
    _with_book("Nina Nu", "Zora Zeta")
    client, _profile = _client()

    first = _author_page(client, letter="m", page_size=2)
    assert _author_names(first) == ["Moritz Mu", "Mia Muller"]
    assert first["previous_cursor"] is None and first["next_cursor"]
    last = _author_page(client, letter="M", page_size=2, cursor=first["next_cursor"])
    # The last page of M stays inside M: no "Nina Nu", and no next page.
    assert _author_names(last) == ["Max Mustermann"]
    assert last["next_cursor"] is None
    back = _author_page(client, letter="M", page_size=2, cursor=last["previous_cursor"])
    assert _author_names(back) == ["Moritz Mu", "Mia Muller"]

    token = first["next_cursor"]
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert client.get("/library/authors/", {"cursor": tampered}).status_code == 400
    # A browse cursor is not an author cursor.
    browse_cursor = search.Cursor("title", "x", 1).encode()
    assert client.get("/library/authors/", {"cursor": browse_cursor}).status_code == 400


@pytest.mark.django_db
def test_author_index_sorts_by_surname_ignoring_case_and_accents() -> None:
    _with_book(
        "Zygmunt Bauman",
        "c.s. forester",
        "john saul",
        "Åke Edwardson",
        "Émile Zola",
        "Örjan Persson",
        "Ḥāmid ʿAbd-aṣ-Ṣamad",
        "[Anonymus AC03112479]",
        "Фёдор Достоевский",
        "Ada Lovelace",
        "Lovelace, Ada",
        "Ludwig van Beethoven",
        "von Kieseritzky",
        "Martin Luther King, Jr.",
    )
    client, _profile = _client()

    everyone = _walk(client, page_size=4)
    latin = [name for name in everyone if name not in ("[Anonymus AC03112479]",)]
    latin.remove("Фёдор Достоевский")
    assert latin == [
        "Ḥāmid ʿAbd-aṣ-Ṣamad",
        "Zygmunt Bauman",
        "Åke Edwardson",
        "c.s. forester",
        "Martin Luther King, Jr.",
        "Ada Lovelace",
        "Lovelace, Ada",
        "Örjan Persson",
        "john saul",
        "Ludwig van Beethoven",
        "von Kieseritzky",
        "Émile Zola",
    ]
    assert len(everyone) == 14

    assert _walk(client, letter="E") == ["Åke Edwardson"]
    assert _walk(client, letter="Z") == ["Émile Zola"]
    assert _walk(client, letter="F") == ["c.s. forester"]
    assert _walk(client, letter="L") == ["Ada Lovelace", "Lovelace, Ada"]
    assert _walk(client, letter="V") == ["Ludwig van Beethoven", "von Kieseritzky"]
    assert _walk(client, letter="#") == ["[Anonymus AC03112479]"]
    assert _walk(client, letter="Д") == ["Фёдор Достоевский"]

    payload = _author_page(client, letter="L")
    assert [item["display_name"] for item in payload["items"]] == [
        "Lovelace, Ada",
        "Lovelace, Ada",
    ]
    assert payload["items"][0]["sort_name"] == "lovelace ada"


@pytest.mark.django_db
def test_author_index_search_matches_every_token_in_any_order() -> None:
    _with_book("Ada Lovelace", "Lovelace, Ada", "Ada Palmer", "Émile Zola", "Linda Lovelace")
    client, _profile = _client()

    assert _walk(client, q="ada lovelace") == ["Ada Lovelace", "Lovelace, Ada"]
    assert _walk(client, q="LOVELACE  ada") == ["Ada Lovelace", "Lovelace, Ada"]
    assert _walk(client, q="lovelace") == ["Ada Lovelace", "Lovelace, Ada", "Linda Lovelace"]
    assert _walk(client, q="emile") == ["Émile Zola"]
    assert _walk(client, q="ÉMILE zola") == ["Émile Zola"]
    assert _walk(client, q="lovelace", page_size=1) == [
        "Ada Lovelace",
        "Lovelace, Ada",
        "Linda Lovelace",
    ]
    assert _walk(client, q="nobody") == []

    page = client.get("/library/authors/", {"view": "html", "q": "lovelace", "page_size": "1"})
    html = page.content.decode()
    assert 'value="lovelace"' in html
    next_href = re.search(r'href="([^"]+)" rel="next"', html)
    assert next_href is not None
    assert parse_qs(urlparse(unescape(next_href.group(1))).query)["q"] == ["lovelace"]


@pytest.mark.django_db
def test_author_index_html_links_to_filtered_book_list() -> None:
    data = _library()
    client, _profile = _client()

    page = client.get("/library/authors/", {"view": "html", "letter": "B"}).content.decode()

    assert f'href="/library/books/?view=html&amp;author_id={data["bob"].pk}"' in page
    assert ">Byte, Bob</a>" in page  # listed by surname
    assert "Lovelace" not in page  # another letter
    assert "Orphan Author" not in page
    assert 'aria-current="true">B</a>' in page
    assert 'href="/library/authors/?view=html&amp;letter=%23"' in page


@pytest.mark.django_db
def test_author_index_files_non_latin_scripts_under_their_own_letters() -> None:
    _with_book(
        "Фёдор Достоевский",
        "Фазиль Искандер",
        "Михаил Булгаков",
        "Ёлкин",
        "Νίκος Καζαντζάκης",
        "Οδυσσέας Ελύτης",
        "שמואל יוסף עגנון",
        "نجيب محفوظ",
        "村上春樹",
        "1001 Nights",
        "Ada Lovelace",
    )
    Author.objects.create(full_name="Ζωή Χωρίς Βιβλία")  # no books: no letter
    client, _profile = _client()

    assert _walk(client, letter="Д") == ["Фёдор Достоевский"]
    assert _walk(client, letter="д") == ["Фёдор Достоевский"]
    assert _walk(client, letter="Е") == ["Ёлкин"]
    assert _walk(client, letter="ё") == ["Ёлкин"]
    assert _walk(client, letter="Κ") == ["Νίκος Καζαντζάκης"]
    assert _walk(client, letter="Ε") == ["Οδυσσέας Ελύτης"]
    assert _walk(client, letter="ע") == ["שמואל יוסף עגנון"]
    assert _walk(client, letter="م") == ["نجيب محفوظ"]
    assert sorted(_walk(client, letter="#")) == ["1001 Nights", "村上春樹"]
    # Paging stays inside the letter.
    assert _walk(client, letter="Б", page_size=1) == ["Михаил Булгаков"]
    assert _walk(client, letter="И", page_size=1) == ["Фазиль Искандер"]
    # Not an index letter: ignored, as before.
    assert len(_walk(client, letter="漢")) == 11

    payload = _author_page(client)
    assert set(payload["letters"]) == {"#", "L", "Б", "Д", "Е", "И", "Ε", "Κ", "ע", "م"}

    page = client.get("/library/authors/", {"view": "html", "letter": "Д"}).content.decode()
    assert '<div class="letter-nav" role="group" aria-label="Cyrillic">' in page
    assert 'aria-current="true">Д</a>' in page
    assert 'role="group" aria-label="Greek">' in page
    assert 'role="group" aria-label="Hebrew" dir="rtl">' in page
    assert 'role="group" aria-label="Arabic" dir="rtl">' in page
    assert ">Β</a>" not in page  # only authors without books
    assert ">Ж</a>" not in page  # no author at all
    assert f'href="/library/authors/?view=html&amp;letter={quote("Д")}"' in page

    landing = client.get("/library/", headers=HTML).content.decode()
    assert 'role="group" aria-label="Cyrillic">' in landing


@pytest.mark.django_db
def test_author_index_letter_bar_is_latin_only_without_other_scripts() -> None:
    _library()
    client, _profile = _client()

    page = client.get("/library/authors/", {"view": "html"}).content.decode()

    assert 'role="group"' not in page
    assert ">Z</a>" in page and 'aria-label="Other: digits, symbols and other scripts"' in page


@pytest.mark.django_db
def test_author_index_query_count_is_independent_of_page_size() -> None:
    for index in range(40):
        Book.objects.create(title=f"B{index}").authors.add(
            Author.objects.create(full_name=f"Writer {index:02d}")
        )
    client, _profile = _client()
    client.get("/library/authors/")

    with CaptureQueriesContext(connection) as small:
        client.get("/library/authors/", {"page_size": "2"})
    with CaptureQueriesContext(connection) as large:
        client.get("/library/authors/", {"page_size": "40", "view": "html"})

    assert len(small) == len(large) <= 7  # +1: the letters present (#261)


@pytest.mark.django_db
def test_author_sort_keyset_walk_matches_first_author_order() -> None:
    _library()
    client, _profile = _client()

    walked: list[str] = []
    payload = client.get("/library/books/", {"sort": "author", "page_size": "2"}).json()
    while True:
        walked += [item["title"] for item in payload["items"]]
        if not payload["next_cursor"]:
            break
        payload = client.get(
            "/library/books/",
            {"sort": "author", "page_size": 2, "cursor": payload["next_cursor"]},
        ).json()

    def first_author(book: Book) -> str:
        names = sorted(author.full_name for author in book.authors.all())
        return names[0] if names else ""

    expected = sorted(Book.objects.all(), key=lambda book: (first_author(book), book.pk))
    assert walked == [book.title for book in expected]


@pytest.mark.django_db
def test_landing_links_round_trip_through_the_browse_html() -> None:
    data = _library()
    client, _profile = _client()
    page = client.get("/library/", headers=HTML).content.decode()
    query = _facet_hrefs(page)["Ada Lovelace"]

    listing = client.get(f"/library/books/?{query}", headers=HTML).content.decode()

    assert urlparse(f"?{query}").query
    assert "Analytical Engines" in listing and "Gears" in listing
    assert "Bits and Bytes" not in listing
    assert data["ada"].full_name in listing


@pytest.mark.django_db
def test_seed_synthetic_library_builds_a_browsable_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO

    from django.core.management import call_command
    from django.core.management.base import CommandError

    from ebook_server.core.models import CoverThumbnail
    from ebook_server.settings import settings as app_settings

    call_command("seed_synthetic_library", "--books", "40", stdout=StringIO())

    assert Book.objects.count() == 40
    assert Book.objects.filter(search_document__isnull=True).count() == 0
    assert CoverThumbnail.objects.count() == 2 * Book.objects.exclude(front_cover=None).count()
    client, _profile = _client()
    page = client.get("/library/", headers=HTML).content.decode()
    assert "Recently added" in page and "/library/covers/" in page

    monkeypatch.setattr(app_settings, "environment", "production")
    with pytest.raises(CommandError):
        call_command("seed_synthetic_library", "--books", "1", stdout=StringIO())
