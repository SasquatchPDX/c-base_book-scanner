"""Contribution points for member corrections of library book metadata (#251).

One saved edit of one book that changes at least one field earns one
``metadata_correction`` event. Further saves of the same book by the same member
within ``BOOK_SCANNER_CONTRIBUTIONS_METADATA_EDIT_WINDOW_MINUTES`` join that event,
so a correction made in several steps is paid once.

The event stops standing when one of its changes is undone: reverted through the
history (at any time), or overwritten with the old value within
``BOOK_SCANNER_CONTRIBUTIONS_METADATA_REVERT_DAYS``. The undoing save records a
``metadata_reverted`` correction and claws the points back immediately; settlement
finds the same reversals for changes made outside the web form.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import contributions
from .models import (
    Book,
    BookMetadataProvenance,
    ContributionEvent,
    ContributionKind,
    ReviewDecisionCorrection,
)

logger = structlog.get_logger(__name__)

KIND = ContributionKind.METADATA_CORRECTION


def edit_window() -> timedelta:
    minutes = int(getattr(settings, "BOOK_SCANNER_CONTRIBUTIONS_METADATA_EDIT_WINDOW_MINUTES", 10))
    return timedelta(minutes=max(0, minutes))


def revert_period() -> timedelta:
    days = int(getattr(settings, "BOOK_SCANNER_CONTRIBUTIONS_METADATA_REVERT_DAYS", 30))
    return timedelta(days=max(0, days))


def normalized(value: Any) -> Any:
    """Compare values ignoring whitespace, case and list order."""
    if value is None:
        return ""
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    if isinstance(value, list | tuple):
        return sorted({str(normalized(entry)) for entry in value} - {""})
    return value


def is_substantive(row: BookMetadataProvenance) -> bool:
    return normalized(row.value) != normalized(row.previous_value)


def _reverted_row_id(row: BookMetadataProvenance) -> int | None:
    details = row.details if isinstance(row.details, dict) else {}
    reverts = details.get("reverts")
    return reverts if isinstance(reverts, int) else None


def _rewarded(row: BookMetadataProvenance, user_id: int) -> bool:
    """A substantive change, except a member undoing their own earlier change."""
    if not is_substantive(row):
        return False
    own_earlier = BookMetadataProvenance.objects.filter(
        book_id=row.book_id,
        field=row.field,
        action=BookMetadataProvenance.Action.SET,
        user_id=user_id,
        pk__lt=row.pk,
    )
    return not any(_undone_by(earlier) == row for earlier in own_earlier)


def _change_ids(event: ContributionEvent) -> list[int]:
    outcome = event.outcome if isinstance(event.outcome, dict) else {}
    return [pk for pk in outcome.get("changes", []) if isinstance(pk, int)]


def _not_clawed_back(queryset: Any) -> Any:
    clawed = ContributionEvent.objects.filter(
        kind=ContributionKind.CLAWBACK, reverses__isnull=False
    ).values("reverses_id")
    return queryset.exclude(pk__in=clawed)


def record_correction(
    book: Book, rows: Iterable[BookMetadataProvenance], *, user: Any
) -> ContributionEvent | None:
    """Award (or extend) the member's correction event for the changes in ``rows``.

    Never raises: recognition must not break metadata editing.
    """
    if not contributions.enabled() or getattr(user, "pk", None) is None:
        return None
    try:
        rewarded = [row for row in rows if _rewarded(row, user.pk)]
        if not rewarded:
            return None
        now = timezone.now()
        change_ids = [row.pk for row in rewarded]
        with transaction.atomic():
            contributions._lock_award_ledger(user.pk)
            recent = (
                _not_clawed_back(
                    ContributionEvent.objects.filter(
                        user_id=user.pk,
                        kind=KIND,
                        book_id=book.pk,
                        state=ContributionEvent.State.SETTLED,
                        occurred_at__gte=now - edit_window(),
                    )
                )
                .order_by("-occurred_at")
                .first()
            )
            if recent is not None:
                recent.outcome = {
                    **recent.outcome,
                    "changes": [*_change_ids(recent), *change_ids],
                }
                recent.save(update_fields=["outcome"])
                return recent
            return contributions.award_event(
                user_id=user.pk,
                kind=KIND,
                outcome_key=f"metadata:{book.pk}:{change_ids[0]}",
                outcome={"book_id": book.pk, "changes": change_ids},
                book_id=book.pk,
                occurred_at=now,
            )
    except Exception:
        logger.exception("contribution_metadata_emit_failed", book_id=book.pk)
        return None


def _undone_by(row: BookMetadataProvenance) -> BookMetadataProvenance | None:
    """The later change that reverted ``row`` or restored its previous value."""
    later = BookMetadataProvenance.objects.filter(
        book_id=row.book_id,
        field=row.field,
        action=BookMetadataProvenance.Action.SET,
        pk__gt=row.pk,
    ).order_by("pk")
    old = normalized(row.previous_value)
    deadline = row.created_at + revert_period()
    for candidate in later:
        if _reverted_row_id(candidate) == row.pk:
            return candidate
        if candidate.created_at <= deadline and normalized(candidate.value) == old:
            return candidate
    return None


def outcome_holds(event: ContributionEvent) -> tuple[bool, str]:
    if ReviewDecisionCorrection.objects.filter(contribution_event=event).exists():
        return False, "metadata change reverted"
    change_ids = _change_ids(event)
    rows = list(BookMetadataProvenance.objects.filter(pk__in=change_ids))
    if not change_ids or len(rows) != len(set(change_ids)):
        return False, "book deleted"
    for row in rows:
        if _undone_by(row) is not None:
            return False, f"{row.field} change reverted"
    return True, ""


def claw_back_reverted(book: Book, *, actor: Any) -> int:
    """Claw back correction events on ``book`` whose changes were just undone."""
    if not contributions.enabled():
        return 0
    count = 0
    try:
        now = timezone.now()
        events = _not_clawed_back(
            ContributionEvent.objects.filter(
                kind=KIND, book_id=book.pk, state=ContributionEvent.State.SETTLED
            )
        )
        for event in events:
            holds, why = outcome_holds(event)
            if holds:
                continue
            with transaction.atomic():
                ReviewDecisionCorrection.objects.create(
                    contribution_event=event,
                    found_by=actor if getattr(actor, "pk", None) is not None else None,
                    source=ReviewDecisionCorrection.Source.METADATA_REVERTED,
                    note=why,
                )
                if contributions._clawback(event, why, now=now, actor=None) is not None:
                    count += 1
    except Exception:
        logger.exception("contribution_metadata_clawback_failed", book_id=book.pk)
    return count
