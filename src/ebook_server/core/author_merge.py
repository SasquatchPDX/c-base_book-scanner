"""Duplicate author records: find them, merge them, undo a merge (#263).

Authors are created per spelling, so one person can have several records
("Ada Lovelace" / "Lovelace, Ada", "john saul" / "John Saul"). Records whose
`Author.match_key` agree are offered as candidate groups; merging is always a
person's decision, never automatic.

A merge moves the book links of the merged authors to the survivor in place, so
every book keeps its author order (`archive_layout.first_author_name` relies on
it), and keeps the merged records with `merged_into` set: their spellings keep
resolving to the survivor, in `resolve_author` and for old `?author_id=` links.
Each merge is logged as an `AuthorMerge`, which is enough to undo it.

All author creation goes through `resolve_author`, so intake does not recreate a
merged spelling or add another case/comma variant of a known author.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

import structlog
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, OuterRef
from django.utils import timezone

from . import author_sort, search
from .models import Author, AuthorMerge, Book

logger = structlog.get_logger(__name__)

FULL_NAME_MAX_LENGTH: Final = 255
GROUPS_PAGE_SIZE: Final = 25


class AuthorMergeError(Exception):
    """A merge or undo that cannot be applied; `status` is the HTTP status to answer."""

    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------- resolving names


def resolve_author(name: str) -> Author | None:
    """The author record for a name from intake, review or an edit ("" gives None).

    In this order: the record with exactly this name (or the author it was merged
    into); an unmerged author with the same match key, so a case, comma or
    initials variant joins the known author; a new record.
    """
    name = name.strip()[:FULL_NAME_MAX_LENGTH].rstrip()
    if not name:
        return None
    exact = Author.objects.filter(full_name=name).select_related("merged_into").first()
    if exact is not None:
        return exact.merged_into or exact
    key = author_sort.author_match_key(author_sort.author_sort_name(name))
    if key:
        known = Author.objects.filter(match_key=key, merged_into__isnull=True).order_by("pk")
        if (match := known.first()) is not None:
            return match
    try:
        with transaction.atomic():
            return Author.objects.create(full_name=name)
    except IntegrityError:  # created concurrently
        author = Author.objects.select_related("merged_into").get(full_name=name)
        return author.merged_into or author


def resolve_authors(names: Iterable[Any]) -> list[Author]:
    """`resolve_author` for every name, without blanks, non-strings or repeats."""
    authors: list[Author] = []
    for name in names:
        if isinstance(name, str) and (author := resolve_author(name)) is not None:
            if all(author.pk != known.pk for known in authors):
                authors.append(author)
    return authors


def canonical_author_id(author_id: int | None) -> int | None:
    """The author an id stands for today: the survivor for a merged record."""
    if author_id is None:
        return None
    merged_into = (
        Author.objects.filter(pk=author_id).values_list("merged_into_id", flat=True).first()
    )
    return merged_into or author_id


# ---------------------------------------------------------- candidate groups


@dataclass(frozen=True)
class GroupMember:
    id: int
    name: str
    book_count: int

    @property
    def display_name(self) -> str:
        return author_sort.split_name(self.name).display


@dataclass(frozen=True)
class DuplicateGroup:
    key: str
    members: list[GroupMember]

    @property
    def suggested_survivor(self) -> GroupMember:
        """The record with the most books (the oldest on a tie)."""
        return max(self.members, key=lambda member: (member.book_count, -member.id))


@dataclass(frozen=True)
class DuplicateGroupsPage:
    groups: list[DuplicateGroup]
    next_after: str | None


def _authors_with_books() -> Any:
    return Author.objects.filter(
        Exists(Book.authors.through.objects.filter(author_id=OuterRef("pk"))),
        merged_into__isnull=True,
    )


def duplicate_groups_page(
    *, after: str = "", query: str = "", page_size: int = GROUPS_PAGE_SIZE
) -> DuplicateGroupsPage:
    """One page of candidate groups: unmerged authors with books sharing a match key.

    Ordered by match key (surname first) and keyset-paginated on it (`after`), so
    every page costs the same. `query` keeps the groups whose key contains every
    folded token of it. Two queries, whatever the page size.
    """
    keys = (
        _authors_with_books()
        .exclude(match_key="")
        .values("match_key")
        .annotate(members=Count("id"))
        .filter(members__gt=1)
        .order_by("match_key")
    )
    if after:
        keys = keys.filter(match_key__gt=after)
    for token in author_sort.search_tokens(query):
        keys = keys.filter(match_key__contains=token)
    page = [row["match_key"] for row in keys[: page_size + 1]]
    has_more = len(page) > page_size
    page = page[:page_size]
    members: dict[str, list[GroupMember]] = defaultdict(list)
    rows = (
        _authors_with_books()
        .filter(match_key__in=page)
        .annotate(book_count=Count("books"))
        .order_by("match_key", "sort_name", "id")
        .values_list("match_key", "id", "full_name", "book_count")
    )
    for key, pk, name, book_count in rows:
        members[key].append(GroupMember(id=pk, name=name, book_count=book_count))
    return DuplicateGroupsPage(
        groups=[DuplicateGroup(key=key, members=members[key]) for key in page if members[key]],
        next_after=page[-1] if has_more and page else None,
    )


# ------------------------------------------------------------------- merging


def merge_authors(*, survivor_id: int, author_ids: Iterable[int], actor: Any) -> AuthorMerge:
    """Merge `author_ids` into `survivor_id` in one transaction (see module docstring).

    Raises `AuthorMergeError` when there is nothing to merge, an author does not
    exist or one of them was merged meanwhile (overlapping merges are rejected,
    never applied in part).
    """
    merged_ids = sorted({int(pk) for pk in author_ids} - {survivor_id})
    if not merged_ids:
        raise AuthorMergeError("Choose at least one other author to merge.", status=400)
    all_ids = sorted({survivor_id, *merged_ids})
    through = Book.authors.through
    with transaction.atomic():
        authors = Author.objects.select_for_update().filter(pk__in=all_ids).order_by("pk")
        records = {author.pk: author for author in authors}
        if len(records) != len(all_ids):
            raise AuthorMergeError("One of these authors no longer exists.", status=404)
        if any(author.merged_into_id is not None for author in records.values()):
            raise AuthorMergeError(
                "One of these authors was merged meanwhile. Reload and try again."
            )

        # Per book, the earliest link of the group stays and points at the survivor.
        moved: list[list[int]] = []
        removed: list[list[int]] = []
        kept: set[int] = set()
        links = (
            through.objects.select_for_update()
            .filter(author_id__in=all_ids)
            .order_by("book_id", "id")
            .values_list("id", "book_id", "author_id")
        )
        for link_id, book_id, author_id in links:
            if book_id in kept:
                removed.append([link_id, book_id, author_id])
                continue
            kept.add(book_id)
            if author_id != survivor_id:
                moved.append([link_id, book_id, author_id])
        through.objects.filter(pk__in=[link[0] for link in removed]).delete()
        through.objects.filter(pk__in=[link[0] for link in moved]).update(author_id=survivor_id)

        repointed = [
            [pk, target]
            for pk, target in Author.objects.filter(merged_into_id__in=merged_ids).values_list(
                "pk", "merged_into_id"
            )
        ]
        Author.objects.filter(merged_into_id__in=merged_ids).update(merged_into_id=survivor_id)
        Author.objects.filter(pk__in=merged_ids).update(merged_into_id=survivor_id)
        merge = AuthorMerge.objects.create(
            survivor_id=survivor_id,
            merged_author_ids=merged_ids,
            merged_names=[records[pk].full_name for pk in merged_ids],
            moved_links=moved,
            removed_links=removed,
            repointed=repointed,
            actor=actor if getattr(actor, "pk", None) is not None else None,
        )
        search.schedule_reindex(sorted(kept))
    logger.info(
        "author_merge",
        merge_id=merge.pk,
        survivor_id=survivor_id,
        merged_count=len(merged_ids),
        book_count=len(kept),
    )
    return merge


def can_undo(merge: AuthorMerge, *, user: Any, is_admin: bool) -> bool:
    """Members undo their own merges; admins undo any."""
    return merge.undone_at is None and (is_admin or merge.actor_id == getattr(user, "pk", None))


def undo_merge(*, merge_id: int, user: Any, is_admin: bool) -> AuthorMerge:
    """Undo a merge: the moved links, the merged records and their aliases return.

    Refused while a later merge involves these authors (undo that first). Links
    changed since the merge are left as they are: a link that was removed from a
    book meanwhile is not brought back, and a book that has the original author
    again keeps it.
    """
    through = Book.authors.through
    with transaction.atomic():
        merge = AuthorMerge.objects.select_for_update().filter(pk=merge_id).first()
        if merge is None:
            raise AuthorMergeError("This merge does not exist.", status=404)
        if merge.undone_at is not None:
            raise AuthorMergeError("This merge was already undone.")
        if not can_undo(merge, user=user, is_admin=is_admin):
            raise AuthorMergeError(
                "Only the member who merged, or an admin, can undo this.", status=403
            )
        survivor_id = merge.survivor_id
        ids = sorted({survivor_id, *merge.merged_author_ids})
        authors = {
            author.pk: author
            for author in Author.objects.select_for_update().filter(pk__in=ids).order_by("pk")
        }
        survivor = authors.get(survivor_id)
        if (
            survivor is None
            or survivor.merged_into_id is not None
            or any(
                authors.get(pk) is None or authors[pk].merged_into_id != survivor_id
                for pk in merge.merged_author_ids
            )
        ):
            raise AuthorMergeError(
                "These authors were merged again later. Undo the later merge first."
            )

        book_ids: set[int] = set()
        by_author: dict[int, list[int]] = defaultdict(list)
        for link_id, book_id, author_id in merge.moved_links:
            by_author[author_id].append(link_id)
            book_ids.add(book_id)
        for author_id, link_ids in by_author.items():
            has_original = through.objects.filter(author_id=author_id).values("book_id")
            through.objects.filter(pk__in=link_ids, author_id=survivor_id).exclude(
                book_id__in=has_original
            ).update(author_id=author_id)

        removed = merge.removed_links
        existing_books = set(
            Book.objects.filter(pk__in={link[1] for link in removed}).values_list("pk", flat=True)
        )
        present = set(
            through.objects.filter(book_id__in=existing_books).values_list("book_id", "author_id")
        )
        taken = set(
            through.objects.filter(pk__in=[link[0] for link in removed]).values_list(
                "pk", flat=True
            )
        )
        restored = []
        for link_id, book_id, author_id in removed:
            if book_id in existing_books and (book_id, author_id) not in present:
                restored.append(
                    through(
                        id=None if link_id in taken else link_id,
                        book_id=book_id,
                        author_id=author_id,
                    )
                )
                present.add((book_id, author_id))
                book_ids.add(book_id)
        through.objects.bulk_create(restored)

        Author.objects.filter(pk__in=merge.merged_author_ids).update(merged_into=None)
        for author_id, previous in merge.repointed:
            Author.objects.filter(pk=author_id, merged_into_id=survivor_id).update(
                merged_into_id=previous
            )
        merge.undone_at = timezone.now()
        merge.undone_by = user if getattr(user, "pk", None) is not None else None
        merge.save(update_fields=["undone_at", "undone_by"])
        search.schedule_reindex(sorted(book_ids))
    logger.info("author_merge_undone", merge_id=merge.pk, book_count=len(book_ids))
    return merge
