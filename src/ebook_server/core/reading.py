"""Per-member reading positions and the "Continue reading" shelf (#260).

The reader panel on a book page reports where the member is (page, chapter, text
page or image, plus the total it knows) and how long they read since the last
report. Positions are private: only the member's own pages read them, nothing
else does, and they earn no contribution points.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import library_visibility, review_reader
from .models import FileVariant, ReadingPosition

# One report covers at most this much reading time; the reader reports every 30 s
# while the member reads, so a larger claim is a stale or forged request.
MAX_SECONDS_PER_REPORT: Final = 120
# Slack on top of the wall-clock time since the previous report (network delays).
REPORT_SLACK_SECONDS: Final = 5
MAX_POSITION: Final = 1_000_000


def min_seconds() -> int:
    """Reading time after which a book counts as started (setting, default 5 minutes)."""
    try:
        value = int(getattr(settings, "BOOK_SCANNER_READING_MIN_SECONDS", 300))
    except (TypeError, ValueError):
        value = 300
    return max(value, 0)


def save_position(
    *, user: Any, variant_id: int, position: int, total: int, seconds: int
) -> ReadingPosition:
    """Store where `user` is in the variant and add the reading time of this report.

    The position is clamped to `1..total` (when the total is known). The added time
    is capped per report and by the time since the previous report, so a replayed
    or forged report cannot put a book on the shelf.
    """
    total = min(max(int(total), 0), MAX_POSITION)
    position = min(max(int(position), 1), total or MAX_POSITION)
    seconds = min(max(int(seconds), 0), MAX_SECONDS_PER_REPORT)
    now = timezone.now()
    with transaction.atomic():
        record = (
            ReadingPosition.objects.select_for_update()
            .filter(user=user, variant_id=variant_id)
            .first()
        )
        if record is None:
            try:
                with transaction.atomic():
                    record = ReadingPosition.objects.create(
                        user=user, variant_id=variant_id, last_read_at=now
                    )
            except IntegrityError:  # created by a concurrent report
                record = ReadingPosition.objects.select_for_update().get(
                    user=user, variant_id=variant_id
                )
        else:
            elapsed = (now - record.last_read_at).total_seconds() + REPORT_SLACK_SECONDS
            seconds = min(seconds, max(int(elapsed), 0))
        record.position = position
        record.total = total
        record.seconds_read += seconds
        record.last_read_at = now
        record.save(update_fields=["position", "total", "seconds_read", "last_read_at"])
    return record


def positions_for(user: Any, variant_ids: list[int]) -> dict[int, ReadingPosition]:
    """The member's stored positions for these variants: variant id -> position."""
    if not variant_ids or getattr(user, "pk", None) is None:
        return {}
    return {
        record.variant_id: record
        for record in ReadingPosition.objects.filter(user=user, variant_id__in=variant_ids)
    }


def forget(user: Any, *, book_id: int | None = None, variant_id: int | None = None) -> int:
    """Delete the member's positions for a book (all its variants) or one variant."""
    records = ReadingPosition.objects.filter(user=user)
    if variant_id is not None:
        records = records.filter(variant_id=variant_id)
    elif book_id is not None:
        records = records.filter(variant__book_id=book_id)
    else:
        return 0
    deleted, _ = records.delete()
    return deleted


@dataclass(frozen=True)
class StartedBook:
    book_id: int
    variant_id: int
    file_format: str
    kind: str
    position: int
    total: int
    last_read_at: Any

    @property
    def source_key(self) -> str:
        return f"v{self.variant_id}"

    @property
    def fraction(self) -> float:
        return min(self.position / self.total, 1.0) if self.total else 0.0

    @property
    def percent(self) -> int:
        return round(self.fraction * 100)

    @property
    def progress_text(self) -> str:
        """ "p. 112 / 340", "Chapter 4 of 23", … for the shelf card."""
        if not self.total:
            return "Started"
        unit = {
            review_reader.PREVIEW_PDF: "p. {position} / {total}",
            review_reader.PREVIEW_DOCUMENT: "Chapter {position} of {total}",
            review_reader.PREVIEW_TEXT: "Page {position} of {total}",
            review_reader.PREVIEW_IMAGES: "Page {position} of {total}",
        }.get(self.kind, "{position} of {total}")
        return unit.format(position=self.position, total=self.total)


def started_books(user: Any, *, limit: int) -> list[StartedBook]:
    """The member's started books, most recently read first, one entry per book.

    Started means at least `min_seconds()` of reading on a variant. Variants and
    books the library no longer shows are left out. One query.
    """
    if getattr(user, "pk", None) is None:
        return []
    servable = library_visibility.library_variants(
        FileVariant.objects.filter(processing_state=FileVariant.ProcessingState.COMPLETE)
    )
    rows = (
        ReadingPosition.objects.filter(
            user=user,
            seconds_read__gte=max(min_seconds(), 1),
            variant__in=servable.values("pk"),
        )
        .order_by("-last_read_at", "-id")
        .values_list(
            "variant__book_id",
            "variant_id",
            "variant__format",
            "position",
            "total",
            "last_read_at",
        )[: limit * 4]
    )
    books: dict[int, StartedBook] = {}
    for book_id, variant_id, file_format, position, total, last_read_at in rows:
        if book_id in books:
            continue
        books[book_id] = StartedBook(
            book_id=book_id,
            variant_id=variant_id,
            file_format=file_format,
            kind=review_reader.preview_kind(file_format),
            position=min(position, total) if total else position,
            total=total,
            last_read_at=last_read_at,
        )
        if len(books) >= limit:
            break
    return list(books.values())
