"""Resume provider identification for reviews with incomplete metadata searches."""

from __future__ import annotations

from argparse import ArgumentParser
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from ebook_server.core.bulk_identification import reidentification_status, reidentify_reviews
from ebook_server.core.models import ImportJob, ReviewTask


class Command(BaseCommand):
    help = "Queue low-priority provider searches for open reviews, or report bulk progress."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--source", choices=[*ImportJob.SourceType.values, "scan"])
        parser.add_argument("--source-location", type=int)
        parser.add_argument("--failed-provider", action="append", default=[])
        parser.add_argument("--missing-provider", action="append", default=[])
        parser.add_argument("--below-score")
        parser.add_argument("--no-candidates", action="store_true")
        parser.add_argument("--limit", type=int)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--status", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        keys: tuple[str, ...]
        if options["status"]:
            counts = reidentification_status()
            keys = (
                "queued",
                "running",
                "waiting for quota",
                "success",
                "failed",
                "discarded",
                "auto-accepted",
                "still in review",
            )
        else:
            limit = options["limit"]
            if limit is not None and limit < 1:
                raise CommandError("--limit must be positive")
            score = None
            if options["below_score"] is not None:
                try:
                    score = Decimal(options["below_score"])
                    if not score.is_finite() or not 0 <= score <= 1:
                        raise InvalidOperation
                except InvalidOperation as exc:
                    raise CommandError("--below-score must be between 0 and 1") from exc
            counts = reidentify_reviews(
                ReviewTask.objects.all(),
                source=options["source"],
                source_location=options["source_location"],
                failed_providers=tuple(options["failed_provider"]),
                missing_providers=tuple(options["missing_provider"]),
                below_score=score,
                no_candidates=options["no_candidates"],
                limit=limit,
                dry_run=options["dry_run"],
            )
            keys = ("eligible", "already active", "scheduled", "unavailable")
        self.stdout.write(", ".join(f"{key}: {counts[key]}" for key in keys))
