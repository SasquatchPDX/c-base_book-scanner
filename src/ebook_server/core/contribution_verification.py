"""Recompute the contribution ledger from its source tables (#242).

Awards are recorded the moment an outcome happens and nightly settlement claws back
outcomes that stopped standing. Neither notices an award that was never recorded (an
emitter bug, an edit through Django admin or SQL that bypassed it) or a ledger row that
does not add up. ``verify`` derives the awards the sources call for and reports every
difference; with ``fix=True`` it repairs them through the normal award and clawback
paths, so the ledger stays append-only.

Uploads are only checked in the clawback direction: whether an archived upload should
have earned points depends on what the library held at that moment (exact duplicates,
existing formats), which the current tables cannot reconstruct.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

import structlog
from django.db.models import F, Min
from django.utils import timezone

from . import contributions, metadata_contributions
from .models import (
    BookMetadataProvenance,
    ContributionEvent,
    ContributionKind,
    ContributionVerification,
    ReviewDecisionCorrection,
    ReviewTask,
    ScanJob,
)

logger = structlog.get_logger(__name__)

#: Differences stored with a run for the admin page; the counts are always complete.
STORED_DIFFERENCES = 200

STALE_AWARD = "stale_award"
MISSING_REVIEW_AWARD = "missing_review_award"
MISSING_SCAN_AWARD = "missing_scan_award"
MISSING_METADATA_AWARD = "missing_metadata_award"
UNPRICED_AWARD = "unpriced_award"
PENDING_AWARD = "pending_award"
CLAWBACK_MISMATCH = "clawback_mismatch"

CATEGORY_LABELS = {
    STALE_AWARD: "Award whose outcome no longer stands, not clawed back",
    MISSING_REVIEW_AWARD: "Resolved review without its award",
    MISSING_SCAN_AWARD: "Scan in the library without its award",
    MISSING_METADATA_AWARD: "Metadata correction without its award",
    UNPRICED_AWARD: "Settled award without points",
    PENDING_AWARD: "Award still pending (run settle_contributions)",
    CLAWBACK_MISMATCH: "Clawback that does not cancel its award",
}


@dataclass
class Difference:
    category: str
    detail: str
    user_id: int | None = None
    event_id: str | None = None
    fixed: bool = False


@dataclass
class VerificationReport:
    skipped: bool = False
    fixed: bool = False
    since: datetime | None = None
    differences: list[Difference] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(difference.category for difference in self.differences))

    @property
    def fixed_count(self) -> int:
        return sum(1 for difference in self.differences if difference.fixed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "skipped": self.skipped,
            "fixed": self.fixed,
            "since": self.since.isoformat() if self.since else None,
            "counts": self.counts,
            "fixed_count": self.fixed_count,
            "differences": [asdict(difference) for difference in self.differences],
            "errors": list(self.errors),
        }


def default_since() -> datetime | None:
    """Outcomes before the first recorded award predate the feature and are not owed."""
    first = ContributionEvent.objects.exclude(
        kind__in=[ContributionKind.ADMIN_ADJUSTMENT, ContributionKind.CLAWBACK]
    ).aggregate(first=Min("occurred_at"))["first"]
    return first if isinstance(first, datetime) else None


# --- Checks ----------------------------------------------------------------------------


def _check_stale_awards(report: VerificationReport, *, fix: bool, now: datetime) -> None:
    clawed = ContributionEvent.objects.filter(
        kind=ContributionKind.CLAWBACK, reverses__isnull=False
    ).values("reverses_id")
    events = (
        ContributionEvent.objects.filter(
            state=ContributionEvent.State.SETTLED,
            kind__in=contributions.OUTCOME_KINDS,
        )
        .exclude(pk__in=clawed)
        .select_related("review_task", "scan_job")
        .order_by("occurred_at")
    )
    for event in events.iterator():
        holds, why = contributions.outcome_holds(event)
        if holds:
            continue
        difference = Difference(
            STALE_AWARD,
            f"{event.get_kind_display()}: {why}",
            user_id=event.user_id,
            event_id=str(event.pk),
        )
        if fix:
            difference.fixed = contributions._clawback(event, why, now=now, actor=None) is not None
        report.differences.append(difference)


def _award_exists(kind: str, user_id: int, outcome_key: str) -> bool:
    return ContributionEvent.objects.filter(
        kind=kind, user_id=user_id, outcome_key=outcome_key
    ).exists()


def _check_reviews(report: VerificationReport, *, fix: bool, since: datetime) -> None:
    # A decision corrected afterwards would be clawed back at once: nothing is owed.
    corrected = ReviewDecisionCorrection.objects.filter(
        review_task__decided_at__lt=F("created_at")
    ).values("review_task_id")
    tasks = (
        ReviewTask.objects.filter(
            state=ReviewTask.State.RESOLVED,
            reviewer__isnull=False,
            decided_at__gte=since,
            decision__in=[
                *contributions._IDENTIFYING_DECISIONS,
                ReviewTask.Decision.MARK_UNIDENTIFIED,
            ],
        )
        .exclude(pk__in=corrected)
        .order_by("decided_at")
    )
    for task in tasks.iterator():
        assert task.decided_at is not None and task.reviewer_id is not None
        kind = (
            ContributionKind.REVIEW_UNIDENTIFIED
            if task.decision == ReviewTask.Decision.MARK_UNIDENTIFIED
            else ContributionKind.REVIEW_RESOLVED
        )
        key = f"review:{task.pk}:{task.decided_at.isoformat()}"
        if _award_exists(kind, task.reviewer_id, key):
            continue
        difference = Difference(
            MISSING_REVIEW_AWARD, f"review #{task.pk}", user_id=task.reviewer_id
        )
        if fix:
            event = contributions.record_review_resolution(task)
            difference.fixed = event is not None
            difference.event_id = str(event.pk) if event is not None else None
        report.differences.append(difference)


def _check_scans(report: VerificationReport, *, fix: bool, since: datetime) -> None:
    jobs = ScanJob.objects.filter(
        state=ScanJob.State.COMPLETE, finished_at__gte=since, book__isnull=False
    ).order_by("finished_at")
    for job in jobs.iterator():
        assert job.finished_at is not None
        if not contributions._scan_has_library_variant(job):
            continue
        owners = contributions._active_page_owners(job) or (
            {job.operator_id: 0} if job.operator_id is not None else {}
        )
        key = f"scan:{job.pk}:{job.finished_at.isoformat()}"
        for user_id in sorted(owners):
            if _award_exists(ContributionKind.SCAN_COMPLETED, user_id, key):
                continue
            difference = Difference(MISSING_SCAN_AWARD, f"scan job {job.pk}", user_id=user_id)
            if fix:
                awarded = {event.user_id for event in contributions.record_scan_completion(job)}
                difference.fixed = user_id in awarded
            report.differences.append(difference)


def _check_metadata(report: VerificationReport, *, fix: bool, since: datetime) -> None:
    covered: set[int] = set()
    for existing in ContributionEvent.objects.filter(kind=ContributionKind.METADATA_CORRECTION):
        covered.update(metadata_contributions._change_ids(existing))
    rows = (
        BookMetadataProvenance.objects.filter(
            source=BookMetadataProvenance.Source.REVIEWER,
            action=BookMetadataProvenance.Action.SET,
            user__isnull=False,
            created_at__gte=since,
            details__via="library",
        )
        .exclude(pk__in=covered)
        .order_by("pk")
    )
    for row in rows.iterator():
        assert row.user_id is not None
        if not metadata_contributions._rewarded(row, row.user_id):
            continue
        if metadata_contributions._undone_by(row) is not None:
            continue  # an award would be clawed back at once: nothing is owed
        difference = Difference(
            MISSING_METADATA_AWARD,
            f"book #{row.book_id} {row.field} change #{row.pk}",
            user_id=row.user_id,
        )
        if fix:
            event = contributions.award_event(
                user_id=row.user_id,
                kind=ContributionKind.METADATA_CORRECTION,
                outcome_key=f"metadata:{row.book_id}:{row.pk}",
                outcome={"book_id": row.book_id, "changes": [row.pk]},
                book_id=row.book_id,
                occurred_at=row.created_at,
            )
            difference.fixed = event is not None
            difference.event_id = str(event.pk) if event is not None else None
        report.differences.append(difference)


def _check_ledger_rows(report: VerificationReport) -> None:
    for event in ContributionEvent.objects.filter(
        state=ContributionEvent.State.SETTLED, points__isnull=True
    ):
        report.differences.append(
            Difference(UNPRICED_AWARD, event.get_kind_display(), event.user_id, str(event.pk))
        )
    for event in ContributionEvent.objects.filter(state=ContributionEvent.State.PENDING):
        report.differences.append(
            Difference(PENDING_AWARD, event.get_kind_display(), event.user_id, str(event.pk))
        )
    clawbacks = ContributionEvent.objects.filter(
        kind=ContributionKind.CLAWBACK, reverses__isnull=False
    ).select_related("reverses")
    for clawback in clawbacks:
        original = clawback.reverses
        assert original is not None
        if (
            original.points is None
            or clawback.points != -original.points
            or clawback.user_id != original.user_id
        ):
            report.differences.append(
                Difference(
                    CLAWBACK_MISMATCH,
                    f"{clawback.points} against {original.points}",
                    clawback.user_id,
                    str(clawback.pk),
                )
            )


# --- Entry points ----------------------------------------------------------------------


def verify(*, fix: bool = False, since: datetime | None = None) -> VerificationReport:
    """Compare the ledger with its sources; repair what can be repaired when ``fix``."""
    report = VerificationReport(fixed=fix)
    if not contributions.enabled():
        report.skipped = True
        return report
    started = timezone.now()
    report.since = since or default_since()
    checks: list[tuple[str, Any]] = [
        ("stale awards", lambda: _check_stale_awards(report, fix=fix, now=started)),
        ("ledger rows", lambda: _check_ledger_rows(report)),
    ]
    if report.since is not None:
        boundary = report.since
        checks += [
            ("reviews", lambda: _check_reviews(report, fix=fix, since=boundary)),
            ("scans", lambda: _check_scans(report, fix=fix, since=boundary)),
            ("metadata", lambda: _check_metadata(report, fix=fix, since=boundary)),
        ]
    for name, check in checks:
        try:
            check()
        except Exception as exc:  # one failing check must not hide the others
            logger.exception("contribution_verification_check_failed", check=name)
            report.errors.append(f"{name}: {exc}")
    ContributionVerification.objects.create(
        started_at=started,
        finished_at=timezone.now(),
        fixed=fix,
        since=report.since,
        counts=report.counts,
        differences=[asdict(d) for d in report.differences[:STORED_DIFFERENCES]],
        errors=report.errors,
    )
    logger.info(
        "contribution_verification_finished",
        fixed=fix,
        counts=report.counts,
        fixed_count=report.fixed_count,
        errors=len(report.errors),
    )
    return report


def latest() -> ContributionVerification | None:
    return ContributionVerification.objects.order_by("-started_at").first()


def category_rows(run: ContributionVerification) -> list[tuple[str, int]]:
    return [(CATEGORY_LABELS.get(key, key), int(count)) for key, count in run.counts.items()]
