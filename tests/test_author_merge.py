"""Duplicate author records: candidates, merge, undo, and name resolution (#263)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ebook_server.core import author_merge, intake, search
from ebook_server.core.author_merge import AuthorMergeError
from ebook_server.core.author_sort import author_match_key, author_sort_name
from ebook_server.core.models import (
    AppUserProfile,
    Author,
    AuthorMerge,
    Book,
    UserRole,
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


def _client(username: str = "merge-member", *, admin: bool = False) -> tuple[Client, Any]:
    profile: AppUserProfile = get_or_create_profile(username)
    if admin:
        profile.role = UserRole.ADMIN
        profile.save(update_fields=["role"])
    client = Client()
    client.force_login(profile.user)
    return client, profile.user


def _author(name: str) -> Author:
    # Bypass resolve_author: these records are the duplicates intake used to create.
    return Author.objects.create(full_name=name)


def _book(title: str, *authors: Author) -> Book:
    book = Book.objects.create(title=title)
    for author in authors:
        book.authors.add(author)  # one add per author: link ids follow the author order
    return book


def _author_names(book: Book) -> list[str]:
    through = Book.authors.through
    return list(
        through.objects.filter(book_id=book.pk)
        .order_by("id")
        .values_list("author__full_name", flat=True)
    )


def _key(name: str) -> str:
    return author_match_key(author_sort_name(name))


# ------------------------------------------------------------------ match key


@pytest.mark.parametrize(
    ("names", "same"),
    [
        (("Ada Lovelace", "Lovelace, Ada"), True),
        (("john saul", "John Saul"), True),
        (("J.R.R. Tolkien", "J. R. R. Tolkien", "Tolkien, J. R. R."), True),
        (("Emile Zola", "Émile Zola", "ZOLA, Émile"), True),
        (("Jean-Paul Sartre", "Jean Paul Sartre"), True),
        (("Ada Lovelace", "Ada Palmer"), False),
        (("Ada Lovelace", "A. Lovelace"), False),
        (("Linda Lovelace", "Ada Lovelace"), False),
    ],
)
def test_match_key(names: tuple[str, ...], same: bool) -> None:
    keys = {_key(name) for name in names}
    assert (len(keys) == 1) is same


def test_match_key_of_punctuation_only_name_is_empty() -> None:
    assert _key("[...]") == ""
    assert _key("Tolkien, J. R. R.") == "tolkien jrr"


# ------------------------------------------------------------ candidate groups


@pytest.mark.django_db
def test_candidate_groups_list_authors_with_books_sharing_a_key() -> None:
    ada, ada_inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    saul, saul_lower = _author("John Saul"), _author("john saul")
    tolkien = [_author(n) for n in ("J.R.R. Tolkien", "J. R. R. Tolkien", "Tolkien, J. R. R.")]
    palmer = _author("Ada Palmer")
    orphan = _author("LOVELACE, ADA")  # no books: not a candidate
    _book("Notes", ada)
    _book("Sketch", ada_inverted)
    _book("Night", saul, saul_lower)
    for index, author in enumerate(tolkien):
        _book(f"Hobbit {index}", author)
    _book("Silmarillion", tolkien[1])
    _book("Too Like the Lightning", palmer)

    page = author_merge.duplicate_groups_page()

    groups = {group.key: [m.name for m in group.members] for group in page.groups}
    assert groups == {
        "lovelace ada": ["Ada Lovelace", "Lovelace, Ada"],
        "saul john": ["John Saul", "john saul"],
        # By sort key, then id: "Tolkien, J. R. R." has the same key as "J. R. R. Tolkien".
        "tolkien jrr": ["J. R. R. Tolkien", "Tolkien, J. R. R.", "J.R.R. Tolkien"],
    }
    assert orphan.full_name not in str(groups)
    tolkien_group = next(group for group in page.groups if group.key == "tolkien jrr")
    assert tolkien_group.suggested_survivor.name == "J. R. R. Tolkien"  # most books
    assert page.next_after is None


@pytest.mark.django_db
def test_candidate_groups_are_keyset_paginated_and_searchable() -> None:
    for surname in ("Alpha", "Beta", "Gamma"):
        _book(f"{surname} 1", _author(f"Ann {surname}"))
        _book(f"{surname} 2", _author(f"{surname}, Ann"))

    first = author_merge.duplicate_groups_page(page_size=2)
    assert [group.key for group in first.groups] == ["alpha ann", "beta ann"]
    assert first.next_after == "beta ann"
    rest = author_merge.duplicate_groups_page(after=first.next_after, page_size=2)
    assert [group.key for group in rest.groups] == ["gamma ann"]
    assert rest.next_after is None

    found = author_merge.duplicate_groups_page(query="GAMMA")
    assert [group.key for group in found.groups] == ["gamma ann"]


@pytest.mark.django_db
def test_duplicates_page_query_count_is_independent_of_page_size() -> None:
    for letter in "abcdefghijkl":  # digits would count as a suffix ("III", years)
        _book(f"A{letter}", _author(f"Ann Writer{letter}"))
        _book(f"B{letter}", _author(f"Writer{letter}, Ann"))
    client, _user = _client()
    client.get("/library/authors/duplicates/")

    with CaptureQueriesContext(connection) as small:
        response = client.get("/library/authors/duplicates/", {"page_size": "2"})
    assert len(response.json()["groups"]) == 2
    with CaptureQueriesContext(connection) as large:
        html = client.get("/library/authors/duplicates/", {"page_size": "12", "view": "html"})
    assert html.content.decode().count('<form method="post"') == 12

    assert len(small) == len(large) <= 6


# -------------------------------------------------------------------- merging


@pytest.mark.django_db
def test_merge_moves_links_keeps_author_order_and_one_link_per_book() -> None:
    ada, inverted, lower = (
        _author("Ada Lovelace"),
        _author("Lovelace, Ada"),
        _author("ada lovelace"),
    )
    babbage = _author("Charles Babbage")
    first = _book("Sketch", babbage, inverted)  # merged author second
    both = _book("Notes", inverted, babbage, ada)  # merged first, survivor third
    three = _book("Letters", lower, ada, inverted)
    own = _book("Own", ada)
    user = get_or_create_profile("merger").user

    merge = author_merge.merge_authors(
        survivor_id=ada.pk, author_ids=[inverted.pk, lower.pk], actor=user
    )

    assert _author_names(first) == ["Charles Babbage", "Ada Lovelace"]
    assert _author_names(both) == ["Ada Lovelace", "Charles Babbage"]  # earlier position kept
    assert _author_names(three) == ["Ada Lovelace"]
    assert _author_names(own) == ["Ada Lovelace"]
    assert set(Author.objects.filter(merged_into=ada).values_list("pk", flat=True)) == {
        inverted.pk,
        lower.pk,
    }
    assert merge.merged_names == ["Lovelace, Ada", "ada lovelace"]
    assert merge.book_count == 3
    assert merge.actor == user


@pytest.mark.django_db
def test_merge_rejects_nothing_missing_and_already_merged() -> None:
    ada, inverted, other = _author("Ada Lovelace"), _author("Lovelace, Ada"), _author("X")

    with pytest.raises(AuthorMergeError) as nothing:
        author_merge.merge_authors(survivor_id=ada.pk, author_ids=[ada.pk], actor=None)
    assert nothing.value.status == 400
    with pytest.raises(AuthorMergeError) as missing:
        author_merge.merge_authors(survivor_id=ada.pk, author_ids=[999_999], actor=None)
    assert missing.value.status == 404

    author_merge.merge_authors(survivor_id=ada.pk, author_ids=[inverted.pk], actor=None)
    # An overlapping merge that a second member submitted from a stale page.
    with pytest.raises(AuthorMergeError) as stale:
        author_merge.merge_authors(survivor_id=other.pk, author_ids=[inverted.pk], actor=None)
    assert stale.value.status == 409
    assert Author.objects.get(pk=inverted.pk).merged_into_id == ada.pk
    assert AuthorMerge.objects.count() == 1


@pytest.mark.django_db
def test_merged_author_disappears_from_index_facets_and_old_ids_resolve() -> None:
    ada, inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    _book("Notes", ada)
    _book("Sketch", inverted)
    _book("Letters", inverted)
    author_merge.merge_authors(survivor_id=ada.pk, author_ids=[inverted.pk], actor=None)
    client, _user = _client()

    index = client.get("/library/authors/", {"letter": "L"}).json()
    assert [(item["name"], item["book_count"]) for item in index["items"]] == [("Ada Lovelace", 3)]
    facets = client.get("/library/books/", {"facets": "author"}).json()["facets"]["author"]
    assert [(item["value"], item["count"]) for item in facets] == [("Ada Lovelace", 3)]
    for author_id in (ada.pk, inverted.pk):
        books = client.get("/library/books/", {"author_id": author_id}).json()
        assert sorted(item["title"] for item in books["items"]) == ["Letters", "Notes", "Sketch"]
    assert author_merge.duplicate_groups_page().groups == []


@pytest.mark.django_db
def test_merged_spelling_and_new_variants_resolve_to_the_survivor() -> None:
    ada, inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    author_merge.merge_authors(survivor_id=ada.pk, author_ids=[inverted.pk], actor=None)
    count = Author.objects.count()

    book = intake._provision_book_from_manual_metadata(
        title="Notes", authors=["Lovelace, Ada", "ADA LOVELACE", " Ada Lovelace ", "", "Mary"]
    )

    assert _author_names(book) == ["Ada Lovelace", "Mary"]
    assert Author.objects.count() == count + 1  # only "Mary" is new
    assert author_merge.resolve_author("   ") is None
    # A variant of a known (unmerged) author joins it instead of a new record.
    saul = _author("John Saul")
    assert author_merge.resolve_author("Saul, John") == saul
    assert author_merge.resolve_author("A. Lovelace") != ada


@pytest.mark.django_db
def test_member_metadata_edit_uses_the_survivor_for_a_merged_spelling() -> None:
    ada, inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    book = _book("Notes", _author("Someone Else"))
    author_merge.merge_authors(survivor_id=ada.pk, author_ids=[inverted.pk], actor=None)
    client, _user = _client()
    url = reverse("library-book-metadata-edit", args=[book.pk])
    revision = client.get(url).context["form"].initial["revision"]

    response = client.post(
        url, {"title": "Notes", "authors": "Lovelace, Ada", "revision": revision}
    )

    assert response.status_code == 302
    assert _author_names(book) == ["Ada Lovelace"]


# ---------------------------------------------------------------------- undo


@pytest.mark.django_db
def test_undo_restores_links_names_and_index_exactly() -> None:
    ada, inverted, lower = (
        _author("Ada Lovelace"),
        _author("Lovelace, Ada"),
        _author("ada lovelace"),
    )
    babbage = _author("Charles Babbage")
    books = [
        _book("Sketch", babbage, inverted),
        _book("Notes", inverted, babbage, ada),
        _book("Letters", lower, ada, inverted),
        _book("Own", ada),
    ]
    through = Book.authors.through
    before = sorted(through.objects.values_list("id", "book_id", "author_id"))
    user = get_or_create_profile("merger").user
    merge = author_merge.merge_authors(
        survivor_id=ada.pk, author_ids=[inverted.pk, lower.pk], actor=user
    )

    author_merge.undo_merge(merge_id=merge.pk, user=user, is_admin=False)

    assert sorted(through.objects.values_list("id", "book_id", "author_id")) == before
    assert [_author_names(book) for book in books] == [
        ["Charles Babbage", "Lovelace, Ada"],
        ["Lovelace, Ada", "Charles Babbage", "Ada Lovelace"],
        ["ada lovelace", "Ada Lovelace", "Lovelace, Ada"],
        ["Ada Lovelace"],
    ]
    assert not Author.objects.filter(merged_into__isnull=False).exists()
    merge.refresh_from_db()
    assert merge.undone_at is not None and merge.undone_by == user
    assert len(author_merge.duplicate_groups_page().groups) == 1
    with pytest.raises(AuthorMergeError):
        author_merge.undo_merge(merge_id=merge.pk, user=user, is_admin=True)


@pytest.mark.django_db
def test_undo_waits_for_a_later_merge_and_chains_unwind() -> None:
    ada, inverted, lower = (
        _author("Ada Lovelace"),
        _author("Lovelace, Ada"),
        _author("ada lovelace"),
    )
    _book("Sketch", inverted)
    _book("Notes", lower)
    first = author_merge.merge_authors(survivor_id=inverted.pk, author_ids=[lower.pk], actor=None)
    second = author_merge.merge_authors(survivor_id=ada.pk, author_ids=[inverted.pk], actor=None)
    # Merging into a merged author's survivor flattens: everyone points at Ada.
    assert set(Author.objects.filter(merged_into=ada).values_list("full_name", flat=True)) == {
        "Lovelace, Ada",
        "ada lovelace",
    }
    assert author_merge.resolve_author("ada lovelace") == ada

    with pytest.raises(AuthorMergeError, match="later merge"):
        author_merge.undo_merge(merge_id=first.pk, user=None, is_admin=True)
    author_merge.undo_merge(merge_id=second.pk, user=None, is_admin=True)
    assert Author.objects.get(pk=lower.pk).merged_into_id == inverted.pk
    author_merge.undo_merge(merge_id=first.pk, user=None, is_admin=True)
    assert not Author.objects.filter(merged_into__isnull=False).exists()
    assert sorted(Book.authors.through.objects.values_list("author_id", flat=True)) == sorted(
        [inverted.pk, lower.pk]
    )


@pytest.mark.django_db
def test_undo_leaves_links_changed_since_the_merge() -> None:
    ada, inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    edited = _book("Edited", inverted)
    deleted = _book("Deleted", inverted, ada)
    kept = _book("Kept", inverted)
    merge = author_merge.merge_authors(survivor_id=ada.pk, author_ids=[inverted.pk], actor=None)
    edited.authors.set([_author("Somebody")])  # a member replaced the author meanwhile
    deleted.delete()

    author_merge.undo_merge(merge_id=merge.pk, user=None, is_admin=True)

    assert _author_names(edited) == ["Somebody"]
    assert _author_names(kept) == ["Lovelace, Ada"]
    assert not Book.objects.filter(pk=deleted.pk).exists()


# --------------------------------------------------------- views and permissions


@pytest.mark.django_db
def test_member_merges_from_the_duplicates_page_and_undoes_from_history() -> None:
    ada, inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    _book("Notes", ada)
    _book("Sketch", inverted)
    _book("Letters", ada)
    client, user = _client()

    page = client.get("/library/authors/duplicates/", headers=HTML).content.decode()
    assert f'name="survivor" value="{ada.pk}" aria-label="Keep Ada Lovelace" checked' in page
    assert f'name="author" value="{inverted.pk}"' in page

    response = client.post(
        "/library/authors/merge/",
        {"survivor": ada.pk, "author": [ada.pk, inverted.pk]},
        headers=HTML,
    )
    assert response.status_code == 302
    merge = AuthorMerge.objects.get()
    assert merge.actor == user
    notice = client.get(response["Location"]).content.decode()
    assert "Merged Lovelace, Ada into Ada Lovelace." in notice
    assert "No duplicate authors found." in notice

    history = client.get("/library/authors/merges/", headers=HTML).content.decode()
    assert f'action="/library/authors/merges/{merge.pk}/undo/"' in history
    undone = client.post(f"/library/authors/merges/{merge.pk}/undo/", headers=HTML)
    assert undone.status_code == 302
    assert Author.objects.get(pk=inverted.pk).merged_into is None


@pytest.mark.django_db
def test_only_the_merging_member_or_an_admin_can_undo() -> None:
    ada, inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    _book("Notes", inverted)
    owner, _user = _client("owner")
    created = owner.post(
        "/library/authors/merge/",
        {"survivor_id": ada.pk, "author_ids": [inverted.pk]},
        content_type="application/json",
    )
    assert created.status_code == 201
    merge_id = created.json()["id"]

    other, _other_user = _client("other-member")
    assert other.get("/library/authors/merges/").json()["items"][0]["can_undo"] is False
    refused = other.post(
        f"/library/authors/merges/{merge_id}/undo/", headers={"Accept": "application/json"}
    )
    assert refused.status_code == 403
    assert owner.get("/library/authors/merges/").json()["items"][0]["can_undo"] is True

    admin, _admin_user = _client("merge-admin", admin=True)
    undone = admin.post(
        f"/library/authors/merges/{merge_id}/undo/", headers={"Accept": "application/json"}
    )
    assert undone.status_code == 200 and undone.json()["undone_at"]


@pytest.mark.django_db
def test_merge_views_reject_bad_input_conflicts_and_anonymous_users() -> None:
    ada, inverted = _author("Ada Lovelace"), _author("Lovelace, Ada")
    client, _user = _client()

    assert client.post("/library/authors/merge/", {"author": [inverted.pk]}).status_code == 400
    assert (
        client.post("/library/authors/merge/", {"survivor": "x", "author": ["y"]}).status_code
        == 400
    )
    ok = client.post("/library/authors/merge/", {"survivor": ada.pk, "author": [inverted.pk]})
    assert ok.status_code == 302
    stale = client.post(
        "/library/authors/merge/", {"survivor": inverted.pk, "author": [ada.pk]}, headers=HTML
    )
    assert stale.status_code == 409
    assert "was merged meanwhile" in stale.content.decode()
    assert client.get("/library/authors/merge/").status_code == 405

    anonymous = Client()
    assert anonymous.get("/library/authors/duplicates/").status_code == 302
    assert anonymous.post("/library/authors/merge/", {"survivor": ada.pk}).status_code == 302
