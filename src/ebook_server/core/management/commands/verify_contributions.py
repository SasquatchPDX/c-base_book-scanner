"""Compare the contribution ledger with its source tables (#242)."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, time
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date

from ebook_server.core import contribution_verification, contributions


class Command(BaseCommand):
    help = (
        "Recompute the awards the source tables call for and report every difference "
        "from the contribution ledger. --fix repairs them through the normal award and "
        "clawback paths. Runs report-only after the daily settlement."
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--fix",
            action="store_true",
            help="Record missing awards and claw back stale ones.",
        )
        parser.add_argument(
            "--since",
            metavar="YYYY-MM-DD",
            help="Check outcomes from this date (default: the first recorded award).",
        )
        parser.add_argument("--json", action="store_true", help="Print the report as JSON.")

    def handle(self, *args: Any, **options: Any) -> None:
        if not contributions.enabled():
            self.stdout.write("contribution recognition is disabled; nothing to do")
            return
        since: datetime | None = None
        if options["since"]:
            day = parse_date(options["since"])
            if day is None:
                raise CommandError("--since must be a date such as 2026-11-01")
            since = timezone.make_aware(datetime.combine(day, time.min))
        report = contribution_verification.verify(fix=options["fix"], since=since)
        if options["json"]:
            self.stdout.write(json.dumps(report.as_dict(), indent=2, default=str))
        else:
            for difference in report.differences:
                state = " (fixed)" if difference.fixed else ""
                self.stdout.write(
                    f"{difference.category}: {difference.detail} "
                    f"user={difference.user_id} event={difference.event_id}{state}"
                )
            for error in report.errors:
                self.stderr.write(f"error: {error}")
            summary = (
                f"{len(report.differences)} difference(s), {report.fixed_count} fixed, "
                f"{len(report.errors)} error(s)"
            )
            style = self.style.WARNING if report.differences else self.style.SUCCESS
            self.stdout.write(style(summary))
        if report.errors:
            raise CommandError("verification checks failed; see the log")
