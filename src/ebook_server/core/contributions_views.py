"""Member profile and contribution recognition pages.

Contribution-only views require ``BOOK_SCANNER_CONTRIBUTIONS_ENABLED``. The
leaderboard additionally requires ``BOOK_SCANNER_LEADERBOARD_ENABLED``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseBase,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import contribution_verification, contributions
from .models import AppUserProfile, ContributionEvent, ContributionKind, ReviewTask
from .view_helpers import (
    _active_library_profile,
    _request_payload,
    _wants_html,
    active_member_required,
)

ERASE_CONFIRMATION = "erase"


def contribution_flags(_request: HttpRequest) -> dict[str, bool]:
    """Expose the contribution feature flags to HTML pages."""
    return {
        "contributions_enabled": contributions.enabled(),
        "leaderboard_enabled": contributions.leaderboard_enabled(),
    }


def _require_enabled() -> None:
    if not contributions.enabled():
        raise Http404("contribution recognition is disabled")


def _member(request: HttpRequest) -> AppUserProfile | None:
    _require_enabled()
    return _active_library_profile(request)


def _decimal_str(value: Decimal) -> str:
    return format(value, "f")


def points_label(points: Decimal) -> str:
    return format(points.normalize(), "f")


def action_estimate(kind: str, user_id: int) -> str | None:
    if not contributions.enabled():
        return None
    return points_label(contributions.preview_points(kind, user_id=user_id))


def award_review_points(request: HttpRequest, task: ReviewTask) -> None:
    event = contributions.record_review_resolution(task)
    if event is not None and event.points is not None and event.points > 0 and _wants_html(request):
        messages.success(request, f"+{points_label(event.points)} points")


def isbn_review_award(task: ReviewTask, user_id: int) -> str | None:
    if not contributions.enabled() or task.reviewer_id != user_id:
        return None
    details = task.decision_payload
    if not isinstance(details, dict) or details.get("resolution_source") != "reviewer_isbn":
        return None
    points = (
        task.contribution_events.filter(
            user_id=user_id,
            kind=ContributionKind.REVIEW_RESOLVED,
            state=ContributionEvent.State.SETTLED,
            occurred_at=task.decided_at,
        )
        .values_list("points", flat=True)
        .first()
    )
    return points_label(points) if points and points > 0 else None


def _profile_location(*, error: str = "") -> str:
    query = {"view": "html"}
    if error:
        query["error"] = error
    anchor = "#contributions" if contributions.enabled() else ""
    return f"{reverse('member-profile')}?{urlencode(query)}{anchor}"


def _event_row(event: ContributionEvent) -> dict[str, Any]:
    return {
        "id": str(event.pk),
        "kind": event.kind,
        "kind_label": event.get_kind_display(),
        "state": event.state,
        "points": _decimal_str(event.points) if event.points is not None else None,
        "own_upload": event.own_upload,
        "reason": event.reason,
        "review_task_id": event.review_task_id,
        "scan_job_id": str(event.scan_job_id) if event.scan_job_id else None,
        "occurred_at": event.occurred_at.isoformat(),
    }


# --- Member pages ------------------------------------------------------------------------


@require_GET
@active_member_required
def my_contributions(request: HttpRequest) -> HttpResponseBase:
    if _active_library_profile(request) is None:
        return HttpResponseForbidden()
    return redirect(_profile_location())


@require_GET
@active_member_required
@never_cache
def member_profile(request: HttpRequest) -> HttpResponseBase:
    profile = _active_library_profile(request)
    if profile is None:
        return HttpResponseForbidden()
    html = _wants_html(request)
    account = {
        "username": profile.user.get_username(),
        "email": profile.user.email,
        "role": profile.role,
        "member_since": profile.created_at,
    }
    data: dict[str, Any] = dict(account)
    card = None
    open_work = 0
    rank = None
    if contributions.enabled():
        card = contributions.scorecard(profile.user)
        open_work = contributions.open_review_count()
        preference = card["preference"]
        if contributions.leaderboard_enabled() and preference and preference.leaderboard_opt_in:
            rank = contributions.leaderboard_rank(profile.user_id)
        if not html:
            data.update(
                all_time_points=_decimal_str(card["all_time_points"]),
                season_points=_decimal_str(card["season_points"]),
                season_start=card["season_start"].isoformat(),
                season_rank=rank,
                accuracy=card["accuracy"],
                open_reviews_you_can_resolve=open_work,
                leaderboard_opt_in=bool(preference and preference.leaderboard_opt_in),
                display_handle=preference.display_handle if preference else "",
                recent=[_event_row(event) for event in card["recent"]],
            )
    if html:
        return render(
            request,
            "core/contributions_scorecard.html",
            {
                "account": account,
                "role_label": profile.get_role_display(),
                "card": card,
                "open_work": open_work,
                "season_rank": rank,
                "admin_link": contributions.enabled() and profile.is_admin(),
                "error": request.GET.get("error", ""),
            },
        )
    return JsonResponse(data)


@require_POST
@active_member_required
def my_leaderboard_preference(request: HttpRequest) -> HttpResponseBase:
    profile = _member(request)
    if profile is None:
        return HttpResponseForbidden()
    payload = _request_payload(request)
    opt_in = str(payload.get("opt_in", "")).lower() in {"1", "true", "on", "yes"}
    if opt_in and str(payload.get("consent", "")).lower() not in {"1", "true", "on", "yes"}:
        return _preference_error(request, "please confirm the consent statement")
    try:
        preference = contributions.set_leaderboard_opt_in(
            user=profile.user,
            opt_in=opt_in,
            handle=str(payload.get("display_handle", "")),
        )
    except contributions.PreferenceError as exc:
        return _preference_error(request, str(exc))
    if _wants_html(request):
        return redirect(_profile_location())
    return JsonResponse(
        {
            "leaderboard_opt_in": preference.leaderboard_opt_in,
            "display_handle": preference.display_handle,
        },
    )


def _preference_error(request: HttpRequest, message: str) -> HttpResponseBase:
    if _wants_html(request):
        return redirect(_profile_location(error=message))
    return HttpResponseBadRequest(message)


def _export_response(data: dict[str, Any], filename: str) -> HttpResponse:
    response = HttpResponse(
        json.dumps(data, indent=2, sort_keys=True),
        content_type="application/json",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    return response


@require_GET
@active_member_required
def my_contributions_export(request: HttpRequest) -> HttpResponseBase:
    profile = _member(request)
    if profile is None:
        return HttpResponseForbidden()
    return _export_response(
        contributions.export_user_data(profile.user),
        "my-contributions.json",
    )


@require_POST
@active_member_required
def my_contributions_erase(request: HttpRequest) -> HttpResponseBase:
    profile = _member(request)
    if profile is None:
        return HttpResponseForbidden()
    payload = _request_payload(request)
    if str(payload.get("confirm", "")).strip().lower() != ERASE_CONFIRMATION:
        return _preference_error(request, f"type '{ERASE_CONFIRMATION}' to confirm")
    result = contributions.erase_user_data(profile.user)
    if _wants_html(request):
        return redirect(_profile_location())
    return JsonResponse({"erased": result})


# --- Shared pages ------------------------------------------------------------------------


def landing_contributions(profile: AppUserProfile) -> dict[str, Any]:
    if not contributions.enabled():
        return {}
    context: dict[str, Any] = {
        "help_library": {
            "stats": contributions.collective_stats(),
            "reviews_available": contributions.open_review_count(),
            "review_points": action_estimate(ContributionKind.REVIEW_RESOLVED, profile.user_id),
            "upload_points": action_estimate(ContributionKind.UPLOAD_ACCEPTED, profile.user_id),
        }
    }
    if contributions.leaderboard_enabled():
        preference = getattr(profile.user, "contributor_preference", None)
        opted_in = bool(preference and preference.leaderboard_opt_in)
        excluded = bool(preference and preference.excluded_from_leaderboard)
        context["season_leaders"] = {
            "rows": contributions.leaderboard(limit=5),
            "own_rank": contributions.leaderboard_rank(profile.user_id) if opted_in else None,
            "show_invite": not opted_in and not excluded,
        }
    return context


@require_GET
@active_member_required
def collective_stats(request: HttpRequest) -> HttpResponseBase:
    profile = _member(request)
    if profile is None:
        return HttpResponseForbidden()
    stats = contributions.collective_stats()
    if _wants_html(request):
        return render(request, "core/contributions_stats.html", {"stats": stats})
    return JsonResponse(stats)


@require_GET
@active_member_required
def leaderboard(request: HttpRequest) -> HttpResponseBase:
    profile = _member(request)
    if not contributions.leaderboard_enabled():
        raise Http404("the leaderboard is disabled")
    if profile is None:
        return HttpResponseForbidden()
    period = "all" if request.GET.get("period") == "all" else "season"
    rows = contributions.leaderboard(period=period)
    season_start = contributions.season_start()
    if _wants_html(request):
        return render(
            request,
            "core/contributions_leaderboard.html",
            {
                "rows": rows,
                "period": period,
                "season_start": season_start,
                "season_kind": contributions.season_kind(),
            },
        )
    return JsonResponse(
        {
            "period": period,
            "season_start": season_start.isoformat(),
            "rows": [{**row, "points": _decimal_str(row["points"])} for row in rows],
        },
    )


# --- Admin ---------------------------------------------------------------------------------


def _review_spot_checks() -> list[ContributionEvent]:
    """Sample about one in twenty recent identifying awards without storing reviewer rankings."""
    events = (
        ContributionEvent.objects.filter(
            kind=ContributionKind.REVIEW_RESOLVED,
            state=ContributionEvent.State.SETTLED,
            occurred_at__gte=timezone.now() - timedelta(days=30),
            review_task__state=ReviewTask.State.RESOLVED,
            review_task__decided_at=F("occurred_at"),
            review_task__reviewer_id=F("user_id"),
            reversals__isnull=True,
        )
        .select_related("review_task")
        .order_by("-occurred_at", "id")[:400]
    )
    return [event for event in events if event.pk.int % 20 == 0][:10]


def _admin(request: HttpRequest) -> AppUserProfile | None:
    profile = _member(request)
    if profile is None or not profile.is_admin():
        return None
    return profile


def _target_user(payload: dict[str, Any]) -> Any:
    username = str(payload.get("username", "")).strip()
    if not username:
        raise contributions.ContributionAdminError("username required")
    user = get_user_model().objects.filter(username__iexact=username).first()
    if user is None:
        raise contributions.ContributionAdminError("no such user")
    return user


def _parse_decimal(raw: object, *, name: str, allow_blank: bool = False) -> Decimal | None:
    text = str(raw if raw is not None else "").strip()
    if not text and allow_blank:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise contributions.ContributionAdminError(f"{name} must be a number") from exc
    if not value.is_finite() or abs(value) > Decimal("10000"):
        raise contributions.ContributionAdminError(f"{name} is out of range")
    return value


def _flag_sampled_review(payload: dict[str, Any], actor: Any) -> str:
    stale = "this review decision has changed; reload the spot checks"
    try:
        event_id = UUID(str(payload.get("event_id", "")))
    except ValueError as exc:
        raise contributions.ContributionAdminError(stale) from exc
    with transaction.atomic():
        event = ContributionEvent.objects.filter(
            pk=event_id,
            kind=ContributionKind.REVIEW_RESOLVED,
            state=ContributionEvent.State.SETTLED,
            reversals__isnull=True,
        ).first()
        if event is None:
            raise contributions.ContributionAdminError(stale)
        task = ReviewTask.objects.select_for_update().filter(pk=event.review_task_id).first()
        if (
            task is None
            or task.decided_at != event.occurred_at
            or task.reviewer_id != event.user_id
        ):
            raise contributions.ContributionAdminError(stale)
        contributions.admin_flag_review_wrong(
            task=task,
            note=str(payload.get("note", "")),
            actor=actor,
        )
    return f"flagged review {task.pk}"


def _apply_admin_action(action: str, payload: dict[str, Any], actor: Any) -> str:
    if action == "adjust":
        user = _target_user(payload)
        points = _parse_decimal(payload.get("points"), name="points")
        assert points is not None
        contributions.admin_adjust(
            user=user,
            points=points,
            reason=str(payload.get("reason", "")),
            actor=actor,
        )
        return f"adjusted {user.get_username()} by {points}"
    if action == "void":
        try:
            event = ContributionEvent.objects.get(pk=str(payload.get("event_id", "")).strip())
        except (ContributionEvent.DoesNotExist, ValueError) as exc:
            raise contributions.ContributionAdminError("no such event") from exc
        contributions.admin_void(event=event, reason=str(payload.get("reason", "")), actor=actor)
        return f"voided {event.pk}"
    if action in {"exclude", "include"}:
        user = _target_user(payload)
        contributions.set_leaderboard_exclusion(
            user=user,
            excluded=action == "exclude",
            reason=str(payload.get("reason", "")),
        )
        return f"{action}d {user.get_username()}"
    if action == "flag_review":
        try:
            task = ReviewTask.objects.get(pk=int(str(payload.get("review_task_id", "")).strip()))
        except (ReviewTask.DoesNotExist, ValueError) as exc:
            raise contributions.ContributionAdminError("no such review task") from exc
        contributions.admin_flag_review_wrong(
            task=task,
            note=str(payload.get("note", "")),
            actor=actor,
        )
        return f"flagged review {task.pk}"
    if action == "flag_sampled_review":
        return _flag_sampled_review(payload, actor)
    if action == "weights":
        specs: dict[str, contributions.WeightSpec] = {}
        for kind, _label in contributions.iter_kinds():
            base = _parse_decimal(payload.get(f"{kind}__base"), name=f"{kind} base")
            per_unit = _parse_decimal(payload.get(f"{kind}__per_unit"), name=f"{kind} per unit")
            cap = _parse_decimal(payload.get(f"{kind}__cap"), name=f"{kind} cap", allow_blank=True)
            assert base is not None and per_unit is not None
            if base < 0 or per_unit < 0 or (cap is not None and cap < 0):
                raise contributions.ContributionAdminError("weights cannot be negative")
            specs[kind] = contributions.WeightSpec(base, per_unit, cap)
        version = contributions.save_weights(specs, actor=actor)
        return f"saved weights version {version}"
    if action == "erase":
        user = _target_user(payload)
        if str(payload.get("confirm", "")).strip().lower() != ERASE_CONFIRMATION:
            raise contributions.ContributionAdminError(f"type '{ERASE_CONFIRMATION}' to confirm")
        contributions.erase_user_data(user)
        return f"erased contribution data of {user.get_username()}"
    if action == "settle":
        report = contributions.settle()
        return f"clawed back {report.clawed_back}, pruned {report.pruned}"
    if action in {"verify", "verify_fix"}:
        verification = contribution_verification.verify(fix=action == "verify_fix")
        return (
            f"verification found {len(verification.differences)} difference(s), "
            f"fixed {verification.fixed_count}"
        )
    raise contributions.ContributionAdminError("unknown action")


@require_http_methods(["GET", "POST"])
@active_member_required
def contributions_admin(request: HttpRequest) -> HttpResponseBase:
    profile = _admin(request)
    if profile is None:
        return HttpResponseForbidden()
    message = ""
    error = ""
    if request.method == "POST":
        payload = _request_payload(request)
        if payload.get("action") == "export":
            try:
                user = _target_user(payload)
            except contributions.ContributionAdminError as exc:
                return HttpResponseBadRequest(str(exc))
            return _export_response(
                contributions.export_user_data(user),
                f"contributions-{user.pk}.json",
            )
        try:
            message = _apply_admin_action(str(payload.get("action", "")), payload, profile.user)
        except contributions.ContributionAdminError as exc:
            error = str(exc)
        if not _wants_html(request):
            if error:
                return HttpResponseBadRequest(error)
            return JsonResponse({"ok": True, "message": message})
    version = contributions.current_weight_version()
    weights = contributions.weights_for_version(version)
    if not _wants_html(request):
        return JsonResponse(
            {
                "weight_version": version,
                "weights": {
                    kind: {
                        "base_points": _decimal_str(spec.base_points),
                        "per_unit_points": _decimal_str(spec.per_unit_points),
                        "cap": _decimal_str(spec.cap) if spec.cap is not None else None,
                    }
                    for kind, spec in weights.items()
                },
            },
        )
    recent = ContributionEvent.objects.select_related("user").order_by("-created_at")[:100]
    verification = contribution_verification.latest()
    return render(
        request,
        "core/contributions_admin.html",
        {
            "message": message,
            "error": error,
            "weight_version": version,
            "weight_rows": [
                (kind, label, weights[kind]) for kind, label in contributions.iter_kinds()
            ],
            "recent": recent,
            "spot_checks": _review_spot_checks(),
            "verification": verification,
            "verification_rows": (
                contribution_verification.category_rows(verification) if verification else []
            ),
        },
        status=400 if error else 200,
    )


@require_GET
@active_member_required
def contributions_admin_export(request: HttpRequest, username: str) -> HttpResponseBase:
    profile = _admin(request)
    if profile is None:
        return HttpResponseForbidden()
    user = get_user_model().objects.filter(username__iexact=username).first()
    if user is None:
        raise Http404("no such user")
    return _export_response(
        contributions.export_user_data(user),
        f"contributions-{user.pk}.json",
    )
