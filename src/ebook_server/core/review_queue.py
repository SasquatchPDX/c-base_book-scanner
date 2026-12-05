"""Permission-scoped review filters and queue navigation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from django.db.models import (
    BooleanField,
    Case,
    Count,
    DecimalField,
    F,
    Func,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Concat, Length, Replace, Round, Substr
from django.http import HttpRequest, QueryDict
from django.urls import reverse

from . import bulk_identification, identification, intake, review_batch
from .models import (
    MetadataCandidate,
    MetadataSearch,
    ProcessingJob,
    ReviewTask,
)
from .view_helpers import _as_positive_int

QUEUE_STATES = (ReviewTask.State.OPEN, ReviewTask.State.CLAIMED)
SORTS = {
    "-created": ("-created_at", "-id"),
    "created": ("created_at", "id"),
    "-confidence": ("-top_score", "-created_at", "-id"),
    "confidence": ("top_score", "-created_at", "-id"),
}
REVIEW_REASONS = {
    "author_conflict": "Author conflict",
    "edition_conflict": "Edition conflict",
    "stronger_title_evidence_disagrees": "Stronger title evidence disagrees",
    "no_provider_authors": "Provider record has no authors",
    "llm_derived": "AI-derived match",
    "ambiguous_tie": "Ambiguous tie",
}
COVERAGE = {
    "incomplete": "Incomplete coverage",
    "failed": "Provider failed or skipped",
    "complete": "All configured providers answered",
}
REIDENTIFICATION = {
    "queued": "Queued",
    "waiting_for_quota": "Waiting for quota",
    "running": "Running",
    "done": "Done",
    "failed": "Failed",
}


def parse_score(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0 <= value <= 1 else None


def _parse_search_date(raw: str) -> str:
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return ""
    return parsed.isoformat() if raw == parsed.isoformat() else ""


def filters_from(params: QueryDict) -> dict[str, Any]:
    choices = {
        "task_type": ReviewTask.TaskType.values,
        "state": QUEUE_STATES,
        "has_candidates": ("yes", "no"),
        "confidence": ("high", "middle", "low", "none", "batch"),
        "coverage": COVERAGE,
        "reidentification": REIDENTIFICATION,
        "multipart": ("yes",),
        "sort": SORTS,
    }
    filters: dict[str, Any] = {}
    for key, values in choices.items():
        value = params.get(key, "").strip()
        filters[key] = value if value in values else "-created" if key == "sort" else ""
    source = params.get("source", "").strip()
    if source in {"upload", "scan"} or (
        source.isascii() and source.isdigit() and len(source) <= 19 and int(source) < 2**63
    ):
        filters["source"] = source
    else:
        filters["source"] = ""
    for key in ("q", "path", "reason", "format", "language"):
        filters[key] = params.get(key, "").replace("\x00", "").strip()[:160]
    filters.update(
        min_score=parse_score(params.get("min_score")),
        max_score=parse_score(params.get("max_score")),
        searched_since=_parse_search_date(params.get("searched_since", "").strip()),
    )
    return filters


def page_size_from(params: QueryDict) -> int:
    return min(
        _as_positive_int(params.get("page_size"), review_batch.queue_page_size()),
        review_batch.MAX_QUEUE_PAGE_SIZE,
    )


def queue_querystring(filters: dict[str, Any], page_size: int, *, page: int | None = None) -> str:
    params = {"view": "html", "page_size": str(page_size)}
    for name, value in filters.items():
        if value is not None and value != "":
            params[name] = f"{value:g}" if isinstance(value, float) else value
    if page is not None:
        params["page"] = str(page)
    return urlencode(params)


def detail_querystring(queue_query: str = "") -> str:
    params = {"view": "html"}
    if queue_query:
        params["return_to"] = queue_query
    return urlencode(params)


def return_querystring(request: HttpRequest) -> str:
    """Rebuild only recognized queue parameters. No caller-supplied path is read."""
    raw = request.POST.get("return_to", "") or request.GET.get("return_to", "")
    if not raw or len(raw) > 4000 or raw.count("&") > 30:
        return ""
    params = QueryDict(raw)
    if params.get("view") != "html":
        return ""
    return queue_querystring(
        filters_from(params), page_size_from(params), page=_as_positive_int(params.get("page"), 1)
    )


def return_url(queue_query: str = "") -> str:
    return f"{reverse('review-queue')}?{queue_query or 'view=html'}"


def detail_url(task_id: int, queue_query: str = "", *, html: bool = False) -> str:
    path = reverse("review-detail", args=[task_id])
    return f"{path}?{detail_querystring(queue_query)}" if queue_query or html else path


def navigation(request: HttpRequest) -> dict[str, str]:
    queue_query = return_querystring(request)
    return {
        "detail_querystring": detail_querystring(queue_query),
        "review_queue_url": return_url(queue_query),
        "review_return_to": queue_query,
    }


def _matching_source() -> Q:
    return Q(import_job=OuterRef("import_job")) | Q(scan_job=OuterRef("scan_job"))


def visible_tasks() -> QuerySet[ReviewTask]:
    return ReviewTask.objects.filter(state__in=QUEUE_STATES)


def filters_active(filters: dict[str, Any]) -> bool:
    return any(value is not None and value != "" for key, value in filters.items() if key != "sort")


def _ranked_score(offset: int) -> Case:
    """The score of the task's `offset`-th best current candidate (#259).

    Same source rule as `metadata_search.current_candidates`: the import job's
    candidates, else the scan job's. One subquery per source instead of an OR, so
    each is a single probe of the `(import_job, score)` / `(scan_job, score)` index;
    with the OR, PostgreSQL ran a BitmapOr per task and row and the facet query
    took seconds.
    """

    def ranked(source: str) -> Subquery:
        candidates = MetadataCandidate.objects.filter(
            **{source: OuterRef(source)}, superseded_at__isnull=True
        ).order_by("-score", "id")
        return Subquery(candidates.values("score")[offset : offset + 1])

    return Case(
        When(import_job__isnull=False, then=ranked("import_job")),
        default=ranked("scan_job"),
        output_field=DecimalField(max_digits=5, decimal_places=2),
    )


def with_top_score(tasks: Any) -> Any:
    return tasks.alias(top_score=_ranked_score(0))


def _batch_ready() -> Q:
    return (
        Q(top_score__gte=Decimal(str(review_batch.batch_min_score())))
        & (
            Q(runner_up_score__isnull=True)
            | Q(lead__gt=round(review_batch.batch_ambiguity_margin(), 6))
        )
        & ~Q(task_type=ReviewTask.TaskType.MULTIPART_WORK)
        & Q(processing_job__isnull=True)
    )


def _with_batch_lead(tasks: Any) -> Any:
    return tasks.alias(
        runner_up_score=_ranked_score(1),
        lead=Round(F("top_score") - F("runner_up_score"), 6),
    )


CONFIDENCE = {
    "high": ("0.90 or higher", Q(top_score__gte=Decimal("0.90"))),
    "middle": (
        "0.75 to below 0.90",
        Q(top_score__gte=Decimal("0.75"), top_score__lt=Decimal("0.90")),
    ),
    "low": ("Below 0.75", Q(top_score__lt=Decimal("0.75"))),
    "none": ("No candidates", Q(top_score__isnull=True)),
}


class _ProviderOutcomes(Func):
    """Predicate on the providers JSON array from the latest applied search."""

    output_field = BooleanField()

    def __init__(self, providers: Any, *, configured: set[str] | None = None) -> None:
        super().__init__(providers)
        self.configured = sorted(configured) if configured is not None else None

    def _provider_predicate(
        self, compiler: Any, *, table: str, provider: str, status: str
    ) -> tuple[str, tuple[Any, ...]]:
        providers, params = compiler.compile(self.source_expressions[0])
        table = table.format(providers=providers)
        if self.configured is None:
            statuses = sorted(bulk_identification.FAILED)
            slots = ", ".join(["%s"] * len(statuses))
            return f"EXISTS (SELECT 1 FROM {table} WHERE {status} IN ({slots}))", (
                *params,
                *statuses,
            )
        if not self.configured:
            return "TRUE", ()
        statuses = sorted(bulk_identification.ANSWERED)
        status_slots = ", ".join(["%s"] * len(statuses))
        provider_slots = ", ".join(["%s"] * len(self.configured))
        return (
            f"(SELECT COUNT(DISTINCT {provider}) FROM {table} "
            f"WHERE {status} IN ({status_slots}) AND {provider} IN ({provider_slots})) = %s",
            (*params, *statuses, *self.configured, len(self.configured)),
        )

    def as_postgresql(self, compiler: Any, connection: Any) -> tuple[str, tuple[Any, ...]]:
        return self._provider_predicate(
            compiler,
            table="jsonb_array_elements({providers}) AS outcome",
            provider="outcome->>'provider_id'",
            status="outcome->>'status'",
        )

    def as_sqlite(
        self, compiler: Any, connection: Any, **extra_context: Any
    ) -> tuple[str, tuple[Any, ...]]:
        return self._provider_predicate(
            compiler,
            table="json_each({providers}) AS outcome",
            provider="json_extract(outcome.value, '$.provider_id')",
            status="json_extract(outcome.value, '$.status')",
        )


def _filter_metadata_search(tasks: Any, filters: dict[str, Any]) -> Any:
    latest = (
        MetadataSearch.objects.filter(_matching_source())
        .exclude(state=MetadataSearch.State.DISCARDED)
        .order_by("-finished_at", "-pk")
    )
    if filters["searched_since"]:
        tasks = tasks.alias(last_search_date=Subquery(latest.values("finished_at")[:1])).filter(
            last_search_date__date__gte=date.fromisoformat(filters["searched_since"])
        )
    coverage = filters["coverage"]
    if not coverage:
        return tasks
    state = Subquery(latest.values("state")[:1])
    providers = Subquery(latest.values("providers")[:1])
    tasks = tasks.filter(processing_job__isnull=True).alias(last_search_state=state)
    if coverage == "failed":
        return tasks.filter(
            Q(last_search_state=MetadataSearch.State.FAILED) | Q(_ProviderOutcomes(providers))
        )
    configured = {provider.provider_id for provider in identification._provider_instances()}
    complete = Q(last_search_state=MetadataSearch.State.COMPLETE) & Q(
        _ProviderOutcomes(providers, configured=configured)
    )
    if coverage == "complete":
        return tasks.filter(complete)
    return tasks.filter(Q(last_search_state__isnull=True) | ~complete)


def _filter_reidentification(tasks: Any, state: str) -> Any:
    latest = ProcessingJob.objects.filter(
        job_type__in=[
            ProcessingJob.JobType.REVIEW_IDENTIFICATION,
            ProcessingJob.JobType.SCAN_IDENTIFICATION,
        ],
        job_id=Coalesce(
            OuterRef("import_job__current_search_job_id"),
            OuterRef("scan_job__current_search_job_id"),
        ),
    )
    tasks = tasks.alias(reidentification_state=Subquery(latest.values("state")[:1]))
    if state == "done":
        return tasks.filter(reidentification_state=ProcessingJob.JobState.SUCCESS)
    if state in {"queued", "waiting_for_quota"}:
        return tasks.alias(
            quota_resume_at=Subquery(
                latest.annotate(resume_at=KeyTextTransform("quota_resume_at", "details")).values(
                    "resume_at"
                )[:1]
            ),
        ).filter(
            reidentification_state=ProcessingJob.JobState.QUEUED,
            quota_resume_at__isnull=state == "queued",
        )
    return tasks.filter(reidentification_state=state)


def _filter_path(tasks: Any, raw: str) -> Any:
    root = Concat(
        Func(
            Replace("import_job__source_location__root_path", Value("\\"), Value("/")),
            Value("/"),
            function="RTRIM",
        ),
        Value("/"),
    )
    return (
        tasks.filter(import_job__source_location__isnull=False)
        .alias(
            clean_path=Replace("source_path_hint", Value("\\"), Value("/")),
            relative_path=Substr(F("clean_path"), Length(root) + 1),
        )
        .filter(clean_path__startswith=root, relative_path__icontains=raw.replace("\\", "/"))
    )


def apply_filters(tasks: Any, filters: dict[str, Any]) -> Any:
    tasks = with_top_score(tasks)
    for key in ("task_type", "state"):
        if filters[key]:
            tasks = tasks.filter(**{key: filters[key]})
    source = filters["source"]
    if source == "upload":
        tasks = tasks.filter(import_job__isnull=False, import_job__source_location__isnull=True)
    elif source == "scan":
        tasks = tasks.filter(scan_job__isnull=False)
    elif source:
        tasks = tasks.filter(import_job__source_location_id=int(source))
    if filters["q"]:
        text = filters["q"]
        tasks = tasks.alias(authors_text=Cast("inferred_authors", TextField())).filter(
            Q(inferred_title__icontains=text)
            | Q(authors_text__icontains=text)
            | Q(source_filename__icontains=text)
        )
    if filters["reason"]:
        tasks = tasks.filter(
            **{f"embedded_metadata__{intake.AUTO_ACCEPT_BLOCKED_KEY}": filters["reason"]}
        )
    if filters["format"]:
        tasks = tasks.filter(import_job__detected_format__iexact=filters["format"])
    if filters["language"]:
        tasks = tasks.alias(file_language=KeyTextTransform("language", "embedded_metadata")).filter(
            file_language__iexact=filters["language"]
        )
    if filters["path"]:
        tasks = _filter_path(tasks, filters["path"])
    if filters["multipart"]:
        tasks = tasks.filter(task_type=ReviewTask.TaskType.MULTIPART_WORK)
    for bound, op in (("min_score", "gte"), ("max_score", "lte")):
        if filters[bound] is not None:
            tasks = tasks.filter(**{f"top_score__{op}": Decimal(str(filters[bound]))})
    if filters["has_candidates"]:
        tasks = tasks.filter(top_score__isnull=filters["has_candidates"] == "no")
    confidence = filters["confidence"]
    if confidence in CONFIDENCE:
        tasks = tasks.filter(CONFIDENCE[confidence][1])
    elif confidence == "batch":
        tasks = _with_batch_lead(tasks).filter(_batch_ready())
    tasks = _filter_metadata_search(tasks, filters)
    if filters["reidentification"]:
        tasks = _filter_reidentification(tasks, filters["reidentification"])
    return tasks.order_by(
        *(
            F("top_score").asc(nulls_last=True)
            if field == "top_score"
            else F("top_score").desc(nulls_last=True)
            if field == "-top_score"
            else field
            for field in SORTS[filters["sort"]]
        )
    )


def _observed(values: Any, labels: dict[str, str] | None = None) -> list[tuple[str, str, int]]:
    return sorted(
        (
            (value, (labels or {}).get(value, value.replace("_", " ")), count)
            for value, count in values
            if isinstance(value, str) and value and value != "null"
        ),
        key=lambda choice: choice[1].casefold(),
    )


# Lower bounds of the confidence bands, highest first; must match `CONFIDENCE`.
_BANDS: tuple[tuple[str, Decimal], ...] = (("high", Decimal("0.90")), ("middle", Decimal("0.75")))


def _confidence_counts(tasks: Any) -> dict[str, int]:
    """Tasks per confidence band, and how many a batch accept could resolve (#259).

    One query reads each task's top and runner-up score (each computed once, in
    the SELECT list), and the bands are counted here. Counting with FILTER
    clauses in SQL inlined both score subqueries into every clause, nine
    correlated subqueries per task, and the cost estimate made PostgreSQL JIT-
    compile the query on every request (10 s on 13k open reviews). The batch
    count uses `review_batch.evaluate_top_candidates`, the rule the batch accept
    applies.
    """
    counts = dict.fromkeys((*CONFIDENCE, "batch"), 0)
    min_score = review_batch.batch_min_score()
    margin = review_batch.batch_ambiguity_margin()
    rows = (
        tasks.order_by()
        .annotate(top=_ranked_score(0), runner_up=_ranked_score(1))
        .values_list("top", "runner_up", "task_type", "processing_job_id")
    )
    for top, runner_up, task_type, processing_job_id in rows:
        if top is None:
            counts["none"] += 1
            continue
        counts[next((band for band, low in _BANDS if top >= low), "low")] += 1
        eligibility = review_batch.evaluate_top_candidates(
            [top] if runner_up is None else [top, runner_up],
            min_score=min_score,
            ambiguity_margin=margin,
        )
        if (
            eligibility.reason == review_batch.ELIGIBLE
            and task_type != ReviewTask.TaskType.MULTIPART_WORK
            and processing_job_id is None
        ):
            counts["batch"] += 1
    return counts


def facets(tasks: Any) -> dict[str, Any]:
    """Counts over visible open/claimed tasks, independent of the current selection."""
    states_and_types = list(
        tasks.order_by().values_list("state", "task_type").annotate(count=Count("pk"))
    )
    states: dict[str, int] = {}
    types: dict[str, int] = {}
    for state, task_type, count in states_and_types:
        states[state] = states.get(state, 0) + count
        types[task_type] = types.get(task_type, 0) + count
    sources = (
        tasks.order_by()
        .annotate(
            source_key=Case(
                When(
                    import_job__source_location__isnull=False,
                    then=Cast("import_job__source_location", TextField()),
                ),
                When(import_job__isnull=False, then=Value("upload")),
                When(scan_job__isnull=False, then=Value("scan")),
                output_field=TextField(),
            ),
            source_label=Case(
                When(
                    import_job__source_location__isnull=False,
                    then=F("import_job__source_location__name"),
                ),
                When(import_job__isnull=False, then=Value("Web uploads")),
                When(scan_job__isnull=False, then=Value("Scan jobs")),
            ),
        )
        .exclude(source_key__isnull=True)
        .values_list("source_key", "source_label")
        .annotate(count=Count("pk"))
    )
    confidence = _confidence_counts(tasks)
    reason = KeyTextTransform(intake.AUTO_ACCEPT_BLOCKED_KEY, "embedded_metadata")
    language = KeyTextTransform("language", "embedded_metadata")
    return {
        "task_type": _observed(types.items(), dict(ReviewTask.TaskType.choices)),
        "state": _observed(states.items(), dict(ReviewTask.State.choices)),
        "source": sorted(sources, key=lambda row: row[1].casefold()),
        "reason": _observed(
            tasks.order_by().values_list(reason).annotate(count=Count("pk")), REVIEW_REASONS
        ),
        "language": _observed(tasks.order_by().values_list(language).annotate(count=Count("pk"))),
        "format": _observed(
            tasks.order_by().values_list("import_job__detected_format").annotate(count=Count("pk"))
        ),
        "confidence": [
            *((key, label, confidence[key]) for key, (label, _) in CONFIDENCE.items()),
            ("batch", "Batch-eligible score", confidence["batch"]),
        ],
    }
