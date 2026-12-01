"""The collaborative library permission model (#245)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from ebook_server.core import contributions, scan_deletion, views
from ebook_server.core.models import (
    Book,
    FileVariant,
    MetadataCandidate,
    ReviewTask,
    ScanJob,
    ScanPage,
    ScanPageImage,
    ScanPageVersion,
    ScanTailorStageState,
    SourceLocation,
    get_or_create_profile,
)
from ebook_server.core.scanner_uploads import scan_storage, scan_storage_location
from ebook_server.jobs import ConfiguredQueue
from tests.test_review_queue_batch import _client, _make_task

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("source_type", ["bulk", "upload", "scan"])
def test_member_can_resolve_other_members_reviews_in_all_supported_ways(source_type: str) -> None:
    uploader = get_or_create_profile("system-source-ingest" if source_type == "bulk" else "owner")
    reviewer = get_or_create_profile("reviewer")
    client = _client(reviewer)
    source = (
        SourceLocation.objects.create(name="Bulk collection", root_path="/mnt/collection")
        if source_type == "bulk"
        else None
    )
    existing_book = Book.objects.create(title="Previously cataloged book")
    for action, expected in (
        ("review-accept-candidate", ReviewTask.Decision.ACCEPT_CANDIDATE),
        ("review-manual-entry", ReviewTask.Decision.MANUAL_ENTRY),
        ("review-merge-existing", ReviewTask.Decision.MERGED_BOOK),
        ("review-mark-unidentified", ReviewTask.Decision.MARK_UNIDENTIFIED),
    ):
        if source_type == "scan":
            scan = ScanJob.objects.create(
                operator=uploader.user, state=ScanJob.State.CAPTURED, provisional_title=action
            )
            task = ReviewTask.objects.create(scan_job=scan, source_filename=action)
            candidate = MetadataCandidate.objects.create(
                scan_job=scan,
                provider_id="test",
                provider_ref=action,
                title="Scanned book",
                authors=["A. Scanner"],
                score=0.9,
            )
        else:
            task = _make_task(uploader.user, action, [0.90], source_location=source)
            candidate = MetadataCandidate.objects.get(import_job=task.import_job)

        assert str(task.pk) in {item["id"] for item in client.get("/reviews/").json()["items"]}
        assert client.get(reverse("review-detail", args=[task.pk])).status_code == 200
        assert contributions.open_review_count() == 1
        response = client.post(
            reverse(action, args=[task.pk]),
            {
                "title": "Manually identified",
                "candidate_id": candidate.pk,
                "book_id": existing_book.pk,
            },
        )
        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.state == ReviewTask.State.RESOLVED
        assert task.decision == expected
        assert task.reviewer_id == reviewer.user_id


def test_queue_distinguishes_empty_filters_from_no_open_reviews() -> None:
    reviewer = get_or_create_profile("empty-queue-reviewer")
    client = _client(reviewer, html=True)
    assert b"Nothing needs review." in client.get("/reviews/").content
    _make_task(reviewer.user, "astronomy", [])
    assert b"No reviews match these filters." in client.get("/reviews/?q=botany").content


@pytest.mark.parametrize("account_state", ["missing_profile", "disabled", "inactive"])
def test_member_routes_forbid_inactive_and_unprovisioned_sessions(account_state: str) -> None:
    if account_state == "missing_profile":
        user = User.objects.create_user(username="unprovisioned")
    else:
        profile = get_or_create_profile("not-active", is_disabled=account_state == "disabled")
        user = profile.user
        if account_state == "inactive":
            user.is_active = False
            user.save(update_fields=["is_active"])

    job = str(uuid4())
    page = str(uuid4())
    routes = [
        "/library/",
        "/library/books/",
        "/library/intake/",
        "/library/books/1/edit/",
        "/imports/upload/",
        f"/imports/{job}/",
        "/reviews/",
        "/reviews/1/",
        "/reviews/1/reader/import/text/",
        "/scan/jobs/",
        f"/scan/jobs/{job}/editor/",
        f"/scan/jobs/{job}/workspace/",
        f"/scan/jobs/{job}/workspace/state/",
        f"/scan/jobs/{job}/workspace/events/",
        f"/scan/jobs/{job}/pages/{page}/stages/deskew/preview/",
        f"/scan/jobs/{job}/pages/{page}/stages/deskew/thumbnail/",
        f"/scan/pages/{page}/image/",
        f"/scan/pages/{page}/thumbnail/",
    ]
    for path in routes:
        client = Client()
        client.force_login(user)
        assert client.get(path).status_code == 403, path


def _scan_with_files() -> tuple[ScanJob, Book, list[str], str]:
    storage = scan_storage()
    location = scan_storage_location()
    book = Book.objects.create(title="Published book")
    job = ScanJob.objects.create(
        book=book, provisional_title="Scan proof", state=ScanJob.State.COMPLETE
    )
    page = ScanPage.objects.create(scan_job=job, logical_sequence_number=1)
    prefix = f"scan-jobs/{job.pk}"
    original = f"{prefix}/0001.png"
    previous_original = f"{prefix}/0001-previous.png"
    for number, identifier in enumerate([previous_original, original], start=1):
        version = ScanPageVersion.objects.create(
            scan_page=page,
            storage_location=location,
            storage_identifier=identifier,
            checksum_sha256=str(number) * 64,
            mime_type="image/png",
            size_bytes=4,
            version=number,
            is_active=number == 2,
        )
    image = ScanPageImage.objects.create(
        version=version,
        storage_location=location,
        work_storage_identifier=f"scan-images/{version.pk}/work.png",
        thumbnail_storage_identifier=f"scan-images/{version.pk}/thumb.jpg",
        full_width=10,
        full_height=10,
        dpi_x=300,
        dpi_y=300,
        work_width=10,
        work_height=10,
    )
    stage_prefix = f"{prefix}/{page.pk}/deskew"
    stage = ScanTailorStageState.objects.create(
        scan_job=job,
        scan_page=page,
        stage=ScanTailorStageState.Stage.DESKEW,
        output_storage_location=location,
        output_storage_identifier=f"{stage_prefix}/v2/work.png",
        preview_storage_location=location,
        preview_storage_identifier=f"{stage_prefix}/v2/preview.jpg",
    )
    artifacts = [
        original,
        previous_original,
        image.work_storage_identifier,
        image.thumbnail_storage_identifier,
        stage.output_storage_identifier,
        stage.preview_storage_identifier,
        f"{stage_prefix}/v1/work.png",
        f"{stage_prefix}/v2/thumbnail.jpg",
        f"thumbnails/v{version.pk}-cache.jpg",
        f"thumbnails/s{stage.pk}-cache.jpg",
    ]
    # Even a legacy library variant whose location overlaps the scan namespace is kept.
    finished = f"{prefix}/published.pdf"
    FileVariant.objects.create(
        book=book,
        storage_location=location,
        storage_identifier=finished,
        format="pdf",
        mime_type="application/pdf",
        original_filename="published.pdf",
        size_bytes=4,
        sha256="3" * 64,
        processing_state=FileVariant.ProcessingState.COMPLETE,
    )
    for artifact in [*artifacts, finished]:
        storage.write_atomic(artifact, b"data")
    return job, book, artifacts, finished


def test_only_admins_can_delete_scans_and_published_files_are_kept(
    settings: Any, tmp_path: Path
) -> None:
    settings.APP_DATA_DIR = tmp_path
    job, book, artifacts, finished = _scan_with_files()
    path = reverse("scan-job-delete", args=[job.pk])
    editor = reverse("scan-job-editor", args=[job.pk])
    member = _client(get_or_create_profile("scan-member"))
    admin = _client(get_or_create_profile("scan-admin", role="admin"))

    assert member.get(path).status_code == 403
    assert member.post(path).status_code == 403
    assert b"Delete scan job" not in member.get(editor).content
    assert b"Delete scan job" in admin.get(editor).content
    confirm = admin.get(path, {"view": "html"}).content
    assert b"Scan proof" in confirm and b"1 page" in confirm and str(job.pk).encode() in confirm
    assert admin.post(path, {"confirm_job_id": job.pk, "page_count": 2}).status_code == 409
    assert admin.post(path, {"confirm_job_id": job.pk, "page_count": 1}).json()["deleted"]
    assert not ScanJob.objects.filter(pk=job.pk).exists()
    assert not ScanPageVersion.objects.exists()
    assert not ScanTailorStageState.objects.exists()
    assert Book.objects.filter(pk=book.pk).exists()
    assert FileVariant.objects.filter(book=book, storage_identifier=finished).exists()
    storage = scan_storage()
    assert storage.exists(finished)
    assert all(not storage.exists(artifact) for artifact in artifacts)


def test_realtime_scan_deletion_dispatches_to_rq(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _client(get_or_create_profile("scan-delete-worker", role="admin"))
    job = ScanJob.objects.create()
    queue = Mock()
    queue.enqueue.return_value.id = "deletion-job"
    monkeypatch.setattr(views, "get_queue", lambda: ConfiguredQueue(queue))
    response = admin.post(
        reverse("scan-job-delete", args=[job.pk]), {"confirm_job_id": job.pk, "page_count": 0}
    )
    assert response.status_code == 202
    assert response.json()["deletion_job_id"] == "deletion-job"
    assert queue.enqueue.call_args.args[0] == scan_deletion.delete_scan_job
    assert ScanJob.objects.filter(pk=job.pk).exists()


def test_scan_deletion_restores_files_if_the_database_cannot_delete(
    settings: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.APP_DATA_DIR = tmp_path
    job, book, artifacts, published = _scan_with_files()
    admin = get_or_create_profile("scan-delete-rollback", role="admin")

    def refuse_deletion(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database deletion failed")

    monkeypatch.setattr(ScanJob, "delete", refuse_deletion)
    with pytest.raises(scan_deletion.ScanDeletionError, match="could not be removed"):
        scan_deletion.delete_scan_job(str(job.pk), admin.user_id, 1)
    assert ScanJob.objects.filter(pk=job.pk).exists()
    assert Book.objects.filter(pk=book.pk).exists()
    storage = scan_storage()
    assert all(storage.exists(path) for path in [*artifacts, published])
