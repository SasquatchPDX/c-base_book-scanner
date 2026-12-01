"""Resolve the scanner's self-declared operator claim for attribution."""

from __future__ import annotations

import structlog
from django.conf import settings
from django.db import transaction

from ebook_server.jobs import get_metadata_queue

from .auth import LdapAuthenticationError, get_ldap3_adapter
from .models import ScanJob, get_or_create_profile

logger = structlog.get_logger(__name__)


def schedule_resolution(job_id: str, name: str) -> None:
    if str(settings.BOOK_SCANNER_LDAP_MODE).lower() == "ldap":
        transaction.on_commit(lambda: _dispatch(job_id, name), robust=True)


def _dispatch(job_id: str, name: str) -> None:
    queue = get_metadata_queue()
    if queue is None:
        resolve_operator(job_id, name)
    else:
        queue.enqueue(resolve_operator, job_id, name)


def resolve_operator(job_id: str, name: str) -> None:
    """Resolve the current hint. An LDAP error leaves it eligible for another lookup."""
    jobs = ScanJob.objects.filter(
        pk=job_id,
        source=ScanJob.Source.SCANNER,
        operator_name=name,
        operator_resolution=ScanJob.OperatorResolution.UNRESOLVED,
    )
    if not jobs.exists() or str(settings.BOOK_SCANNER_LDAP_MODE).lower() != "ldap":
        return
    try:
        identity = get_ldap3_adapter().lookup_scan_operator(name)
    except LdapAuthenticationError:
        logger.warning("scan_operator_lookup_unavailable", scan_job_id=job_id)
        return
    with transaction.atomic():
        # Replay or a late LDAP response must never change a newer name.
        job = jobs.select_for_update().first()
        if job is None:
            return
        if identity is None:
            job.operator_resolution = ScanJob.OperatorResolution.ANONYMOUS
        else:
            profile = get_or_create_profile(identity.username)
            job.operator_id = profile.user_id
            job.operator_resolution = ScanJob.OperatorResolution.MEMBER
            user = profile.user
            user_updates = []
            if not user.password:
                user.set_unusable_password()
                user_updates.append("password")
            if identity.email and not user.email:
                user.email = identity.email
                user_updates.append("email")
            if user_updates:
                user.save(update_fields=user_updates)
        job.save(update_fields=["operator", "operator_resolution", "updated_at"])
