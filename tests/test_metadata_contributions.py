"""Contribution points for metadata corrections on library books (#251)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ebook_server.core import contributions, scanner_opf
from ebook_server.core.models import (
    AppUserProfile,
    Book,
    BookMetadataProvenance,
    ContributionEvent,
    ContributionKind,
    Genre,
    ReviewDecisionCorrection,
    get_or_create_profile,
)

pytestmark = pytest.mark.django_db

KIND = ContributionKind.METADATA_CORRECTION


@pytest.fixture
def enabled(settings: Any) -> Iterator[Any]:
    settings.BOOK_SCANNER_CONTRIBUTIONS_ENABLED = True
    settings.BOOK_SCANNER_CONTRIBUTIONS_DAILY_SOFT_CAP = 50
    settings.BOOK_SCANNER_CONTRIBUTIONS_METADATA_EDIT_WINDOW_MINUTES = 10
    settings.BOOK_SCANNER_CONTRIBUTIONS_METADATA_REVERT_DAYS = 30
    cache.clear()
    yield settings
    cache.clear()


def _client(uid: str) -> tuple[AppUserProfile, Client]:
    profile = get_or_create_profile(uid)
    client = Client()
    client.force_login(profile.user)
    return profile, client


def _form(client: Client, book: Book) -> dict[str, Any]:
    response = client.get(reverse("library-book-metadata-edit", args=[book.pk]))
    initial = response.context["form"].initial
    return {
        "revision": initial["revision"],
        "title": initial["title"],
        "authors": initial["authors"],
        "isbn": initial["isbn"],
        "language": initial["language"],
        "publisher": initial["publisher"],
        "description": initial["description"],
        "genres": initial["genres"],
    }


def _save(client: Client, book: Book, **changes: Any) -> None:
    data = {**_form(client, book), **changes}
    response = client.post(reverse("library-book-metadata-edit", args=[book.pk]), data)
    assert response.status_code == 302, response.content


def _revert(client: Client, book: Book, change: BookMetadataProvenance) -> None:
    history = client.get(reverse("library-book-metadata-history", args=[book.pk]))
    response = client.post(
        reverse("library-book-metadata-revert", args=[book.pk, change.pk]),
        {"revision": history.context["revision"]},
    )
    assert response.status_code == 302


def _events(profile: AppUserProfile) -> Any:
    return ContributionEvent.objects.filter(user=profile.user, kind=KIND)


def _total(profile: AppUserProfile) -> Decimal:
    return contributions.scorecard(profile.user)["all_time_points"]


def _age(event: ContributionEvent, **delta: Any) -> None:
    ContributionEvent.objects.filter(pk=event.pk).update(
        occurred_at=event.occurred_at - timedelta(**delta)
    )


def test_changing_one_field_records_one_correction_at_its_weight(enabled: Any) -> None:
    book = Book.objects.create(title="Dune Mesiah")
    member, client = _client("corrector")
    assert (
        b"Save metadata \xc2\xb7 +4"
        in client.get(reverse("library-book-metadata-edit", args=[book.pk])).content
    )
    _save(client, book, title="Dune Messiah", publisher="Ace")
    event = _events(member).get()
    assert event.points == Decimal("4.00")
    assert event.state == ContributionEvent.State.SETTLED
    assert event.book_id == book.pk
    assert len(event.outcome["changes"]) == 2  # two fields, one award
    assert KIND in dict(contributions.iter_kinds())  # admins can tune the weight


def test_unchanged_or_whitespace_and_case_only_saves_earn_nothing(enabled: Any) -> None:
    book = Book.objects.create(title="Neuromancer", publisher="Ace")
    member, client = _client("tidy")
    _save(client, book)
    _save(client, book, title="  neuromancer ", publisher="ACE")
    assert not _events(member).exists()


def test_genre_change_counts_like_a_field_change(enabled: Any) -> None:
    book = Book.objects.create(title="Hyperion")
    genre = Genre.objects.create(name="Dying-earth space opera")
    member, client = _client("genre-editor")
    _save(client, book, genres=[genre.pk])
    assert _events(member).get().points == Decimal("4.00")


def test_saves_within_the_window_count_once(enabled: Any) -> None:
    book = Book.objects.create(title="Foundaton")
    member, client = _client("stepwise")
    _save(client, book, title="Foundation")
    _save(client, book, publisher="Gnome Press")
    event = _events(member).get()
    assert len(event.outcome["changes"]) == 2

    _age(event, minutes=11)
    _save(client, book, language="en")
    assert _events(member).count() == 2
    assert _total(member) == Decimal("8.00")


def test_history_revert_by_someone_else_claws_back_and_shows_on_scorecard(
    enabled: Any,
) -> None:
    book = Book.objects.create(title="The Left Hand of Darkness")
    author, author_client = _client("vandal")
    reviewer, reviewer_client = _client("restorer")
    _save(author_client, book, title="Left Hand")
    change = book.metadata_provenance.get(field="title")

    _revert(reviewer_client, book, change)

    event = _events(author).get()
    correction = ReviewDecisionCorrection.objects.get(contribution_event=event)
    assert correction.source == ReviewDecisionCorrection.Source.METADATA_REVERTED
    assert correction.found_by == reviewer.user
    clawback = ContributionEvent.objects.get(kind=ContributionKind.CLAWBACK, reverses=event)
    assert clawback.points == Decimal("-4.00")
    assert _total(author) == Decimal("0.00")
    # Reverting someone else's wrong change is itself a correction.
    assert _total(reviewer) == Decimal("4.00")

    card = author_client.get(reverse("member-profile") + "?view=html")
    assert b"Clawback" in card.content and b"title change reverted" in card.content

    # Settlement agrees and does not claw back twice.
    report = contributions.settle()
    assert report.clawed_back == 0
    assert _total(author) == Decimal("0.00")


def test_reverting_or_restoring_own_change_nets_zero(enabled: Any) -> None:
    book = Book.objects.create(title="Solaris")
    member, client = _client("second-thoughts")
    _save(client, book, publisher="Walker")
    event = _events(member).get()
    _age(event, minutes=11)  # outside the window: the revert is a separate save
    _revert(client, book, book.metadata_provenance.get(field="publisher"))
    assert _events(member).count() == 1
    assert _total(member) == Decimal("0.00")

    _save(client, book, publisher="Faber")
    _save(client, book, publisher="")  # undo within the window
    assert _total(member) == Decimal("0.00")


def test_restoring_old_value_within_period_claws_back_but_not_after(enabled: Any) -> None:
    first = Book.objects.create(title="Ubik", publisher="Doubleday")
    second = Book.objects.create(title="Valis", publisher="Bantam")
    author, author_client = _client("author")
    _, other_client = _client("other")
    _save(author_client, first, publisher="Wrong Press")
    _save(author_client, second, publisher="Other Press")
    old_change = second.metadata_provenance.get(field="publisher")
    BookMetadataProvenance.objects.filter(pk=old_change.pk).update(
        created_at=old_change.created_at - timedelta(days=31)
    )

    _save(other_client, first, publisher="Doubleday")
    _save(other_client, second, publisher="Bantam")

    events = {event.book_id: event for event in _events(author)}
    assert ContributionEvent.objects.filter(reverses=events[first.pk]).exists()
    assert not ContributionEvent.objects.filter(reverses=events[second.pk]).exists()


def test_reviewer_decision_restoring_old_value_is_clawed_back_by_settlement(
    enabled: Any,
) -> None:
    book = Book.objects.create(title="Kindred")
    author, client = _client("hasty")
    _save(client, book, title="Kindred Spirits")
    reviewer = get_or_create_profile("reviewer").user
    scanner_opf.set_field(
        book,
        "title",
        "Kindred",
        source=BookMetadataProvenance.Source.REVIEWER,
        user=reviewer,
        details={"via": "review"},
    )
    report = contributions.settle()
    assert report.clawed_back == 1
    assert _total(author) == Decimal("0.00")


def test_soft_cap_applies_to_metadata_corrections(enabled: Any) -> None:
    book = Book.objects.create(title="Kiln People")
    member, client = _client("busy")
    now = timezone.now()
    ContributionEvent.objects.create(
        user=member.user,
        kind=ContributionKind.REVIEW_RESOLVED,
        state=ContributionEvent.State.SETTLED,
        points=Decimal("50"),
        outcome_key="seed",
        occurred_at=now,
        settle_after=now,
        settled_at=now,
    )
    _save(client, book, publisher="Tor")
    event = _events(member).get()
    assert event.points == Decimal("2.00")
    assert "soft cap" in event.reason


def test_disabled_feature_records_nothing(settings: Any) -> None:
    settings.BOOK_SCANNER_CONTRIBUTIONS_ENABLED = False
    book = Book.objects.create(title="Babel-17")
    _, client = _client("quiet")
    _save(client, book, publisher="Ace")
    assert not ContributionEvent.objects.exists()
