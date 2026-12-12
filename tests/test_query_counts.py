"""Regression checks for repeated work on member-facing pages."""

from pathlib import Path

import pytest
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

from ebook_server.core.models import (
    Book,
    CoverImage,
    ImportJob,
    MetadataCandidate,
    ReviewTask,
    ScanPage,
    ScanTailorStageState,
    ScanTodo,
    get_or_create_profile,
)
from tests.test_library import _configure_storage, _seed_cover_image
from tests.test_scan_jobs import _create_scan_job, _upload_scan_page


def _query_count(client: Client, url: str) -> int:
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)
    assert response.status_code == 200
    return len(queries)


@pytest.mark.django_db
def test_catalog_and_review_query_counts(client: Client, tmp_path: Path) -> None:
    user = get_or_create_profile("reader").user
    client.force_login(user)
    (tmp_path / "library-artifacts").mkdir()
    with override_settings(APP_DATA_DIR=tmp_path):
        storage = _configure_storage(tmp_path)
    urls = ["/library/books/", "/library/?view=html", "/reviews/", "/reviews/?view=html"]
    for index in range(10):
        book = Book.objects.create(title=f"Book {index}")
        _seed_cover_image(
            book, storage, position=CoverImage.CoverPosition.FRONT, filename="front.png"
        )
        job = ImportJob.objects.create(uploader=user, source_type=ImportJob.SourceType.UPLOAD)
        ReviewTask.objects.create(import_job=job)
        for score in (0.25, 0.75):
            MetadataCandidate.objects.create(
                import_job=job, provider_ref=str(score), score=score, title=book.title
            )
        if index == 0:
            baseline = [_query_count(client, url) for url in urls]
    assert [_query_count(client, url) for url in urls] == baseline
    items = client.get("/reviews/").json()["items"]
    assert len(items) == 10
    for task in items:
        assert task["candidate_count"] == 2
        assert [c["score"] for c in task["candidates"]] == [0.75, 0.25]


@pytest.mark.django_db
def test_workspace_and_job_detail_query_counts(tmp_path: Path) -> None:
    client, job = _create_scan_job("operator")
    detail = f"/scan/jobs/{job.id}/"
    url = detail + "workspace/"
    with override_settings(APP_DATA_DIR=tmp_path):
        _upload_scan_page(client, str(job.id), 1, "single", b"first", filename="first.png")
        page = job.pages.get()
        ScanTodo.objects.create(scan_page=page, scan_job=job)
        cold = _query_count(client, url)
        warm = _query_count(client, url)
        detail_count = _query_count(client, detail)
        for index in range(10, 1, -1):
            ScanPage.objects.create(scan_job=job, logical_sequence_number=index)
        assert _query_count(client, url) == cold
        assert _query_count(client, detail) == detail_count
        with CaptureQueriesContext(connection) as queries:
            data = client.get(url).json()
        assert len(queries) == warm
        assert all(q["sql"].startswith("SELECT") for q in queries)

    assert [p["logical_sequence_number"] for p in data["pages"]] == list(range(1, 11))
    first = data["pages"][0]
    assert first["open_rescan_todos"] == 1
    stages = first["stages"]
    assert stages[0]["input_scan_page_version_id"] == int(first["active_version"]["id"])
    for before, after in zip(stages, stages[1:], strict=False):
        assert after["input_stage_state_id"] == before["id"]

    stage_url = f"{detail}pages/{page.id}/stages/"
    with CaptureQueriesContext(connection) as reads:
        assert client.get(stage_url).json()["stages"] == stages
        assert client.get(stage_url + "deskew/").json()["stages"] == stages
    assert all(q["sql"].startswith("SELECT") for q in reads)

    # A partial chain is repaired without losing the operator's settings.
    ScanTailorStageState.objects.filter(pk=stages[1]["id"]).update(
        input_stage_state=None, algorithm="", parameters={"angle": 2.5}, revision=4
    )
    repaired = client.get(url).json()["pages"][0]["stages"][1]
    assert repaired["input_stage_state_id"] == stages[0]["id"]
    assert repaired["algorithm"] == stages[1]["algorithm"]
    assert repaired["parameters"] == {"angle": 2.5}
    assert repaired["revision"] == 4
