"""Member-facing contribution estimates, feedback and privacy."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlencode
from uuid import UUID

import pytest
from bs4 import BeautifulSoup
from django.urls import reverse
from django.utils import timezone

from ebook_server.core import contributions
from ebook_server.core.models import (
    ContributionEvent,
    ContributionKind,
    ProcessingJob,
    ReviewDecisionCorrection,
    ReviewTask,
    ScanJob,
)
from tests.test_contributions import (  # noqa: F401
    _admin,
    _client,
    _finished_scan,
    _member,
    _scan_review,
    _settled_points,
)
from tests.test_contributions import enabled as contribution_settings  # noqa: F401
from tests.test_review_queue_batch import _make_task

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("contribution_settings")]


def test_landing_leaderboard_shows_five_public_handles_and_only_own_rank(settings: Any) -> None:
    settings.BOOK_SCANNER_LEADERBOARD_ENABLED = True
    for rank in range(1, 7):
        member = _member(f"private-uid-{rank}")
        _settled_points(member.user, str(7 - rank))
        contributions.set_leaderboard_opt_in(
            user=member.user, opt_in=True, handle=f"Bookbinder {rank}"
        )
    outsider = _member("private-outsider")
    _settled_points(outsider.user, "999")
    home = reverse("library-home") + "?view=html"
    viewer = _client(outsider)
    landing = BeautifulSoup(viewer.get(home).content, "html.parser")
    board = landing.select_one("section[aria-labelledby='season-leaders-heading']")
    assert board is not None
    assert [row.span.text for row in board.select("ol li") if row.span] == [
        f"Bookbinder {rank}" for rank in range(1, 6)
    ]
    assert "Join the leaderboard" in board.text
    assert "private-" not in board.text
    assert "Your rank" not in board.text
    assert "Help the library" in landing.text
    nav = landing.select_one("nav[aria-label='Main navigation']")
    assert nav is not None
    assert "Recognition admin" not in nav.text and "My contributions" not in nav.text

    rank_six = _client(_member("private-uid-6"))
    assert b"Your rank is #6" in rank_six.get(home).content
    assert rank_six.get("/me/").json()["season_rank"] == 6
    settings.BOOK_SCANNER_LEADERBOARD_ENABLED = False
    disabled_board = viewer.get(home).content
    assert b"Season leaderboard" not in disabled_board
    assert b"Help the library" in disabled_board


def test_current_review_weights_appear_on_buttons_and_actual_points_are_confirmed(
    settings: Any,
) -> None:
    reviewer = _member("personal-reviewer")
    resolved = contributions.DEFAULT_WEIGHTS[ContributionKind.REVIEW_RESOLVED]
    unidentified = contributions.DEFAULT_WEIGHTS[ContributionKind.REVIEW_UNIDENTIFIED]
    contributions.save_weights(
        {
            ContributionKind.REVIEW_RESOLVED: replace(resolved, base_points=Decimal("7")),
            ContributionKind.REVIEW_UNIDENTIFIED: replace(unidentified, base_points=Decimal("2")),
        },
        actor=reviewer.user,
    )
    task = _scan_review(reviewer.user)
    client = _client(reviewer)
    filters = "view=html&source=scan&sort=-confidence&page_size=5"
    detail_url = reverse("review-detail", args=[task.pk])
    detail = client.get(
        detail_url + "?" + urlencode({"view": "html", "return_to": filters})
    ).content.decode()
    assert "Create book · +7" in detail
    assert "Link to book · +7" in detail
    assert "Mark unidentified · +2" in detail
    assert (
        "Start import · +2 per new book or format"
        in client.get(
            reverse("imports-upload"),
        ).content.decode()
    )

    return_field = BeautifulSoup(detail, "html.parser").select_one('input[name="return_to"]')
    assert return_field is not None
    response = client.post(
        reverse("review-mark-unidentified", args=[task.pk]),
        {"return_to": str(return_field["value"])},
        HTTP_ACCEPT="text/html",
        follow=True,
    )
    assert response.status_code == 200 and b"+2 points" in response.content
    queue_filters = parse_qs(response.request["QUERY_STRING"])
    assert queue_filters["source"] == ["scan"]
    assert queue_filters["sort"] == ["-confidence"]
    assert queue_filters["page_size"] == ["5"]
    assert client.get("/me/").json()["all_time_points"] == "2.00"

    settings.BOOK_SCANNER_CONTRIBUTIONS_ENABLED = False
    assert b"per new book or format" not in client.get(reverse("imports-upload")).content


def test_batch_feedback_totals_only_awarded_points() -> None:
    reviewer = _admin()
    accepted = _make_task(reviewer.user, "clear-candidate", [0.98])
    ambiguous = _make_task(reviewer.user, "ambiguous-candidate", [0.98, 0.97])
    client = _client(reviewer)
    queue = client.get(reverse("review-queue") + "?view=html").content.decode()
    assert "Accept top candidate for selected · up to +3 per review" in queue
    result = client.post(
        reverse("review-batch-accept") + "?view=html",
        {"task_ids": [accepted.pk, ambiguous.pk]},
    )
    assert result.status_code == 200
    assert b"1 accepted" in result.content
    assert b"+3 points" in result.content


def test_scan_estimate_and_completed_award_are_private_to_contributor() -> None:
    scanner = _member("scan-operator")
    other_member = _member("other-operator")
    scan = _finished_scan({scanner.user: 2}, operator=scanner.user)
    assert scan.finished_at is not None
    awards = contributions.record_scan_completion(scan)
    assert len(awards) == 1 and awards[0].points
    finalization = ProcessingJob.objects.create(
        job_type=ProcessingJob.JobType.SCAN_FINALIZATION,
        state=ProcessingJob.JobState.SUCCESS,
        started_at=scan.finished_at,
        finished_at=scan.finished_at,
        details={"scan_job_id": str(scan.pk)},
    )
    status_url = reverse("scan-finalization-job-status", args=[finalization.job_id]) + "?view=html"
    assert b"+5.1 points" in _client(scanner).get(status_url).content
    assert b"+5.1 points" not in _client(other_member).get(status_url).content

    scan.state = ScanJob.State.CAPTURED
    scan.save(update_fields=["state"])
    editor_url = reverse("scan-job-editor", args=[scan.pk])
    assert "Finish… · ≈ +5.1" in _client(scanner).get(editor_url).content.decode()
    assert "≈ +" not in _client(other_member).get(editor_url).content.decode()


def test_admin_spot_check_sample_is_stable_and_links_to_review() -> None:
    admin = _admin()
    task = _scan_review(admin.user)
    now = timezone.now()
    task.state = ReviewTask.State.RESOLVED
    task.decided_at = now
    task.reviewer = admin.user
    task.save(update_fields=["state", "decided_at", "reviewer"])
    event = ContributionEvent.objects.create(
        id=UUID(int=20),
        user=admin.user,
        kind=ContributionKind.REVIEW_RESOLVED,
        state=ContributionEvent.State.SETTLED,
        points=Decimal("3"),
        occurred_at=now,
        settle_after=now,
        settled_at=now,
        review_task=task,
        outcome_key=f"spot-check:{task.pk}",
    )
    url = reverse("contributions-admin") + "?view=html"
    client = _client(admin)
    assert client.get(url).context["spot_checks"] == [event]
    assert client.get(url).context["spot_checks"] == [event]
    assert _client(_member("no-access")).get(url).status_code == 403
    payload = {"action": "flag_sampled_review", "event_id": str(event.pk), "note": "Wrong author"}
    assert client.post(url, payload).status_code == 200
    assert ReviewDecisionCorrection.objects.filter(review_task=task).count() == 1
    task.decided_at = now + timedelta(seconds=1)
    task.save(update_fields=["decided_at"])
    stale = client.post(url, payload)
    assert stale.status_code == 400
    assert b"review decision has changed" in stale.content
    assert ReviewDecisionCorrection.objects.filter(review_task=task).count() == 1
