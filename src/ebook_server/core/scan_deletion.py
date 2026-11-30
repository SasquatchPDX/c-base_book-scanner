"""Delete a scan and its working files while preserving the published library."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import structlog
from django.db import transaction

from ebook_server.storage import LocalFilesystemStorage, cap_filename, ensure_path_storage_ready

from .book_deletion import BookDeletionError, QuarantinedArtifact, _restore_quarantined
from .models import (
    CoverImage,
    CoverThumbnail,
    FileVariant,
    ScanJob,
    ScanPageImage,
    ScanPageVersion,
    StorageLocation,
)
from .scan_job_ids import normalize_scan_job_id
from .scanner_uploads import SCANNING_NAMESPACE, scan_storage
from .storage_registry import filesystem_backend_for_location

logger = structlog.get_logger(__name__)


class ScanDeletionError(RuntimeError):
    """The scan could not be deleted safely."""


def _job_artifacts(job: ScanJob) -> Iterator[tuple[StorageLocation | None, str]]:
    storage = scan_storage()
    versions = ScanPageVersion.objects.filter(scan_page__scan_job=job)
    version_ids = set()
    for version in versions.select_related("storage_location").iterator():
        version_ids.add(version.pk)
        yield version.storage_location, version.storage_identifier
        image_prefix = f"scan-images/{version.pk}"
        if storage.exists(image_prefix):
            for entry in storage.inventory(prefix=image_prefix):
                yield None, entry.identifier
    for image in (
        ScanPageImage.objects.filter(version__scan_page__scan_job=job)
        .select_related("storage_location")
        .iterator()
    ):
        yield image.storage_location, image.work_storage_identifier
        yield image.storage_location, image.thumbnail_storage_identifier
    for state in job.stage_states.select_related(
        "output_storage_location", "preview_storage_location"
    ).iterator():
        yield state.output_storage_location, state.output_storage_identifier
        yield state.preview_storage_location, state.preview_storage_identifier
        if "/" in state.output_storage_identifier:
            yield (
                state.output_storage_location,
                state.output_storage_identifier.rsplit("/", 1)[0] + "/thumbnail.jpg",
            )
    for cover in job.covers.select_related("storage_location").iterator():
        yield cover.storage_location, cover.storage_identifier
    for log in job.logs.select_related("storage_location").iterator():
        if log.staging_identifier:
            yield None, log.staging_identifier
        if log.storage_location is not None and log.storage_location.identifier == "scan":
            yield log.storage_location, log.storage_identifier

    # Include revisions already replaced in the database, and the scanner's job JSONL.
    # Match the complete canonical job id with a trailing slash, never a partial id.
    prefix = f"{SCANNING_NAMESPACE}/{job.pk}"
    if storage.exists(prefix):
        for entry in storage.inventory(prefix=prefix, limit=2_000_000):
            yield None, entry.identifier

    if storage.exists("thumbnails"):
        stage_ids = set(job.stage_states.values_list("id", flat=True))
        for entry in storage.inventory(prefix="thumbnails", limit=2_000_000):
            match = re.fullmatch(r"thumbnails/([vs])([0-9]+)-[^/]+\.jpg", entry.identifier)
            if match and int(match[2]) in (version_ids if match[1] == "v" else stage_ids):
                yield None, entry.identifier


def _library_paths(job: ScanJob) -> set[Path]:
    """Resolved paths of linked book artifacts, including legacy shared references."""
    if job.book_id is None:
        return set()
    paths: set[Path] = set()
    for queryset in (
        FileVariant.objects.filter(book_id=job.book_id),
        CoverImage.objects.filter(book_id=job.book_id),
        CoverThumbnail.objects.filter(cover__book_id=job.book_id),
    ):
        for row in queryset.select_related("storage_location").iterator():
            storage = filesystem_backend_for_location(row.storage_location)
            paths.add(storage.resolve_location(row.storage_identifier))
    return paths


def delete_scan_job(job_id: str, admin_user_id: int, expected_page_count: int) -> bool:
    """RQ entry point. Quarantine files, remove the scan graph, then purge the files."""
    if normalize_scan_job_id(job_id) != job_id:
        raise ScanDeletionError("Invalid scan job id.")
    default_storage = scan_storage()
    quarantined: list[QuarantinedArtifact] = []
    try:
        ensure_path_storage_ready(Path(default_storage.root))
        with transaction.atomic():
            job = ScanJob.objects.select_for_update().filter(pk=job_id).first()
            if job is None:
                return False
            if job.state == ScanJob.State.FINALIZING:
                raise ScanDeletionError("Wait until scan finalization finishes.")
            if job.pages.count() != expected_page_count:
                raise ScanDeletionError("The page count changed. Review the job before deleting.")
            keep = _library_paths(job)
            collected: set[Path] = set()
            checked_roots: set[str] = set()
            for location, identifier in _job_artifacts(job):
                if not identifier or (location is not None and location.read_only):
                    continue
                storage = filesystem_backend_for_location(location) if location else default_storage
                if storage.root not in checked_roots:
                    ensure_path_storage_ready(Path(storage.root))
                    checked_roots.add(storage.root)
                path = storage.resolve_location(identifier)
                if path in keep or path in collected:
                    continue
                try:
                    entry = storage.entry(identifier)
                except FileNotFoundError:
                    continue
                if not entry.regular:
                    raise ScanDeletionError("A scan artifact is not a regular file.")
                collected.add(path)
                destination = f".trash/scans/{job_id}/{uuid.uuid4().hex}-{cap_filename(path.name)}"
                storage.move(identifier, destination)
                quarantined.append(QuarantinedArtifact(storage, identifier, destination))
            job.delete()
    except Exception as exc:
        try:
            _restore_quarantined(quarantined)
        except BookDeletionError as restore_error:
            logger.exception("scan_job_delete_restore_failed", scan_job_id=job_id)
            raise ScanDeletionError("Scan files could not be restored.") from restore_error
        if isinstance(exc, ScanDeletionError):
            raise
        raise ScanDeletionError("Scan files could not be removed safely.") from exc

    for artifact in quarantined:
        try:
            artifact.backend.delete(artifact.quarantine_identifier)
            if isinstance(artifact.backend, LocalFilesystemStorage):
                artifact.backend.prune_empty_parents(artifact.quarantine_identifier)
                artifact.backend.prune_empty_parents(artifact.original_identifier)
        except OSError:
            logger.exception("scan_job_delete_cleanup_failed", scan_job_id=job_id)
    logger.info(
        "scan_job_deleted",
        scan_job_id=job_id,
        admin_user_id=admin_user_id,
        page_count=expected_page_count,
        files=len(quarantined),
    )
    return True
