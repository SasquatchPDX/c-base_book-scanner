"""verify_contributions: recompute the ledger from its sources (#242)."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ebook_server.core import contribution_verification as verification
from ebook_server.core import contributions
from ebook_server.core.models import (
    Book,
    ContributionEvent,
    ContributionKind,
    ContributionVerification,
    ReviewDecisionCorrection,
    ReviewTask,
)
from tests.test_contributions import (  # noqa: F401
    _admin,
    _client,
    _finished_scan,
    _member,
    _merge,
    _scan_review,
    enabled,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("enabled")]


def _categories(report: verification.VerificationReport) -> list[str]:
    return sorted(difference.category for difference in report.differences)


def _resolved_review(reviewer_uid: str = "admin") -> tuple[ReviewTask, Any]:
    admin = _admin(reviewer_uid)
    task = _scan_review(_member(f"op-{reviewer_uid}").user)
    _merge(_client(admin), task, Book.objects.create(title=f"Book {reviewer_uid}"))
    task.refresh_from_db()
    return task, admin


def test_consistent_ledger_has_no_differences() -> None:
    _resolved_review()
    scanner = _member("s").user
    contributions.record_scan_completion(_finished_scan({scanner: 2}, operator=scanner))
    report = verification.verify()
    assert report.differences == [] and report.errors == []
    run = ContributionVerification.objects.get()
    assert run.total == 0 and run.fixed is False


def test_missing_review_award_is_reported_then_repaired() -> None:
    _resolved_review("first")  # gives the ledger its start date
    task, admin = _resolved_review("second")
    ContributionEvent.objects.filter(review_task=task).delete()  # bypassed emitter

    report = verification.verify()
    assert _categories(report) == [verification.MISSING_REVIEW_AWARD]
    assert not ContributionEvent.objects.filter(review_task=task).exists()  # report only

    repaired = verification.verify(fix=True)
    assert repaired.fixed_count == 1
    event = ContributionEvent.objects.get(review_task=task)
    assert (event.user_id, event.points) == (admin.user_id, Decimal("3.00"))
    assert event.occurred_at == task.decided_at
    assert verification.verify().differences == []


def test_corrected_review_is_not_owed_an_award() -> None:
    _resolved_review("first")
    task, _ = _resolved_review("second")
    ContributionEvent.objects.filter(review_task=task).delete()
    ReviewDecisionCorrection.objects.create(
        review_task=task, source=ReviewDecisionCorrection.Source.ADMIN
    )
    assert verification.verify().differences == []


def test_stale_award_is_clawed_back_only_with_fix() -> None:
    task, admin = _resolved_review()
    ReviewTask.objects.filter(pk=task.pk).update(state=ReviewTask.State.OPEN)  # via SQL

    assert _categories(verification.verify()) == [verification.STALE_AWARD]
    assert not ContributionEvent.objects.filter(kind=ContributionKind.CLAWBACK).exists()

    verification.verify(fix=True)
    clawback = ContributionEvent.objects.get(kind=ContributionKind.CLAWBACK)
    assert clawback.user_id == admin.user_id and clawback.points == Decimal("-3.00")
    assert verification.verify().differences == []


def test_missing_scan_award_is_repaired() -> None:
    _resolved_review()
    alice = _member("alice").user
    job = _finished_scan({alice: 4}, operator=alice)
    report = verification.verify(fix=True)
    assert _categories(report) == [verification.MISSING_SCAN_AWARD]
    assert ContributionEvent.objects.filter(
        kind=ContributionKind.SCAN_COMPLETED, scan_job=job, user=alice
    ).exists()


def test_missing_metadata_award_is_repaired() -> None:
    _resolved_review()
    member = _member("editor")
    client = Client()
    client.force_login(member.user)
    book = Book.objects.create(title="Wrong")
    form = client.get(reverse("library-book-metadata-edit", args=[book.pk])).context["form"]
    client.post(
        reverse("library-book-metadata-edit", args=[book.pk]),
        {"revision": form.initial["revision"], "title": "Right"},
    )
    ContributionEvent.objects.filter(kind=ContributionKind.METADATA_CORRECTION).delete()

    report = verification.verify(fix=True)
    assert _categories(report) == [verification.MISSING_METADATA_AWARD]
    event = ContributionEvent.objects.get(kind=ContributionKind.METADATA_CORRECTION)
    assert event.user_id == member.user_id and event.points == Decimal("4.00")
    assert verification.verify().differences == []


def test_ledger_row_problems_are_reported() -> None:
    task, _ = _resolved_review()
    award = ContributionEvent.objects.get(review_task=task)
    now = timezone.now()
    ContributionEvent.objects.create(
        user_id=award.user_id,
        kind=ContributionKind.CLAWBACK,
        outcome_key=f"clawback:{award.pk}",
        state=ContributionEvent.State.SETTLED,
        points=Decimal("-1"),
        reverses=award,
        occurred_at=now,
        settle_after=now,
        settled_at=now,
    )
    ContributionEvent.objects.create(
        user_id=award.user_id,
        kind=ContributionKind.REVIEW_UNIDENTIFIED,
        outcome_key="legacy",
        occurred_at=now - timedelta(days=1),
        settle_after=now,
    )
    assert _categories(verification.verify()) == [
        verification.CLAWBACK_MISMATCH,
        verification.PENDING_AWARD,
    ]


def test_outcomes_before_the_first_award_are_not_owed() -> None:
    task, _ = _resolved_review()
    ContributionEvent.objects.all().delete()
    assert verification.verify().differences == []  # no ledger yet: nothing to compare
    assert task.decided_at is not None
    report = verification.verify(since=task.decided_at - timedelta(minutes=1))
    assert _categories(report) == [verification.MISSING_REVIEW_AWARD]


def test_command_reports_json_and_disabled_feature(settings: Any) -> None:
    _resolved_review()
    out = StringIO()
    call_command("verify_contributions", "--json", stdout=out)
    assert json.loads(out.getvalue())["counts"] == {}

    settings.BOOK_SCANNER_CONTRIBUTIONS_ENABLED = False
    out = StringIO()
    call_command("verify_contributions", stdout=out)
    assert "disabled" in out.getvalue()


def test_daily_settlement_records_a_verification() -> None:
    _resolved_review()
    out = StringIO()
    call_command("settle_contributions", stdout=out)
    assert "verification: 0 difference(s)" in out.getvalue()
    assert contributions.settle_job()["verification"] == {}
    assert ContributionVerification.objects.count() == 2


def test_admin_page_shows_last_result_and_can_repair() -> None:
    _resolved_review("first")
    task, _ = _resolved_review("second")
    ContributionEvent.objects.filter(review_task=task).delete()
    client = _client(_admin())
    page = client.get("/contributions/admin/?view=html")
    assert b"Ledger verification" in page.content and b"Not run yet" in page.content

    client.post("/contributions/admin/?view=html", {"action": "verify"})
    page = client.get("/contributions/admin/?view=html")
    assert b"1 difference" in page.content
    assert b"Resolved review without its award: 1" in page.content

    response = client.post("/contributions/admin/", {"action": "verify_fix"})
    assert response.json()["message"] == "verification found 1 difference(s), fixed 1"
    assert ContributionEvent.objects.filter(review_task=task).exists()
