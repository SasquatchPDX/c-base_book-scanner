"""Maintain the contribution ledger and reconcile legacy awards."""

from __future__ import annotations

import argparse
from typing import Any

from django.core.management.base import BaseCommand

from ebook_server.core import contribution_verification, contributions
from ebook_server.jobs import get_queue


class Command(BaseCommand):
    help = (
        "Reconcile legacy contribution events, claw back reversed outcomes, fold "
        "expired detail into monthly totals, then verify the ledger against its "
        "sources (report only). Run daily (see deploy/systemd)."
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--enqueue",
            action="store_true",
            help="Hand the run to an RQ worker instead of running it in this process.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not contributions.enabled():
            self.stdout.write("contribution recognition is disabled; nothing to do")
            return
        if options["enqueue"]:
            queue = get_queue()
            if queue is not None:
                job = queue.enqueue(contributions.settle_job)
                self.stdout.write(f"enqueued settlement job {getattr(job, 'id', '')}")
                return
            self.stdout.write("no queue configured; running in this process")
        report = contributions.settle()
        self.stdout.write(
            self.style.SUCCESS(
                f"settled {report.settled}, voided {report.voided}, clawed back "
                f"{report.clawed_back}, pruned {report.pruned}, errors {len(report.errors)}",
            ),
        )
        verification = contribution_verification.verify()
        self.stdout.write(
            f"verification: {len(verification.differences)} difference(s) "
            "(details: manage.py verify_contributions)"
        )
