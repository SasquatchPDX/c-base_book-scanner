"""Django settings for the project."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import MutableMapping
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

import dj_database_url
import django_stubs_ext
import structlog
from pydantic import Field, PositiveInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .core.provider_runtime import ProviderBudget

BASE_DIR = Path(__file__).resolve().parent.parent
django_stubs_ext.monkeypatch()

if os.environ.get("PYTEST_VERSION"):
    # A deployment `.env` in the working directory (env_file below) must never point the
    # test suite at the deployment's own PostgreSQL role or LDAP mode. PYTEST_VERSION is
    # set by pytest itself before this module is ever imported, and os.environ outranks
    # `.env` in pydantic-settings' source precedence, so this always wins.
    os.environ.setdefault("BOOK_SCANNER_DATABASE_URL", "")
    os.environ.setdefault("BOOK_SCANNER_REDIS_URL", "")
    os.environ.setdefault("BOOK_SCANNER_LDAP_MODE", "stub")
try:
    _APP_VERSION = _package_version("ebook-server")
except PackageNotFoundError:  # pragma: no cover - running from a bare checkout
    _APP_VERSION = "0"
DEFAULT_METADATA_USER_AGENT = (
    f"ebook-server/{_APP_VERSION} "
    "(+https://github.com/SasquatchPDX/c-base_book-scanner; self-hosted hackerspace library)"
)
DEV_SECRET_KEY = "dev-only-secret-change-me-before-production-0123456789abcdef"
SCANNER_KEY_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class Settings(BaseSettings):
    environment: Literal["development", "test", "production"] = "development"
    secret_key: SecretStr = SecretStr(DEV_SECRET_KEY)
    debug: bool = False
    allowed_hosts: list[str] = ["localhost", "127.0.0.1", "testserver"]
    default_database_url: str = "sqlite:///db.sqlite3"
    database_url: str | None = None
    # PostgreSQL JIT for the app's connections (#259). Off by default: the app runs
    # short queries, and JIT compilation cost seconds on every review-queue load.
    database_jit: bool = False
    storage_root: str = str(BASE_DIR / "data" / "storage")
    storage_require_existing_root: bool = True
    storage_sentinel_file: str = ""
    # Free space to keep on the archive volume (bytes); 0 disables the check.
    storage_min_free_bytes: int = 2 * 1024 * 1024 * 1024
    # On-disk layout for files written to the archive (see core.archive_layout):
    # "author_title" (Author/Title/, Calibre-style), "calibre" (Author/Title (id)/),
    # "job" (the original books/<import job id>/), or a custom template.
    archive_layout: str = "author_title"
    # Write a Calibre-compatible metadata.opf into each book's archive folder (derived,
    # regenerated in the background when metadata changes; see core.book_opf).
    write_book_opf: bool = True
    source_min_age_seconds: int = 60
    ingest_max_auto_attempts: int = 3
    ingest_batch_size: int = 100
    ingest_max_per_hour: int = 0
    # Exclusive worker lease on an ImportJob; 0 = queue job timeout + 5 minutes.
    ingest_lease_seconds: int = 0
    sidecar_covers_enabled: bool = True
    # Cover thumbnails (#28): a regenerable cache on the application VM. Empty root means
    # `<storage_root>/cover-thumbnails`. With an accel prefix (for example
    # `/_protected/cover-thumbnails/`) Django checks permissions and hands the file to
    # nginx with X-Accel-Redirect; see deploy/nginx/book-scanner.conf.
    cover_thumbnail_root: str = ""
    cover_thumbnail_accel_prefix: str = ""
    # ScanTailor previews, working images and page thumbnails (#195). With an accel
    # prefix (for example `/_protected/scan-artifacts/`) Django checks the session and
    # nginx sends the file from `<APP_DATA_DIR>/scan-artifacts`; see
    # deploy/nginx/book-scanner.conf.
    scan_artifact_accel_prefix: str = ""
    # Unreferenced thumbnail files are deleted by `collect_cover_thumbnails` only after
    # this grace period, so a worker that just saw a shared file can still publish it.
    cover_thumbnail_gc_grace_seconds: int = 24 * 60 * 60
    multipart_detection: bool = True
    sidecar_metadata_enabled: bool = True
    redis_url: str | None = None
    queue_name: str = "ebook-server"
    queue_job_timeout_seconds: int = 30 * 60
    queue_result_ttl_seconds: int = 24 * 60 * 60
    queue_failure_ttl_seconds: int = 7 * 24 * 60 * 60
    queue_retry_max: int = 3
    queue_retry_intervals: list[int] = [30, 120, 600]
    # Metadata lookups (scan identification, scanner-OPF completion and provider check,
    # review "Search again") run on their own queue so they never wait behind
    # ScanTailor stage jobs (#227). Workers list it before the main queue.
    metadata_queue_name: str = "metadata"
    interactive_queue_name: str = "interactive"
    # Look up missing scanner-OPF fields automatically when an OPF arrives (#227).
    scan_metadata_completion: bool = True
    ldap_mode: str = "stub"
    ldap_server_uri: str = ""
    ldap_user_dn_template: str = ""
    ldap_user_search_base: str = ""
    ldap_user_search_filter: str = "(uid={username})"
    ldap_service_bind_dn: str = ""
    ldap_service_bind_password: SecretStr = SecretStr("")
    ldap_email_attribute: str = "mail"
    ldap_connect_timeout: float = 5.0
    ldap_start_tls: bool = False
    ldap_ca_file: str = ""
    ldap_tls_require_cert: bool = True
    ldap_username_attribute: str = "uid"
    log_level: str = "INFO"
    metrics_enabled: bool = True
    metrics_bearer_token: SecretStr = SecretStr("")
    max_upload_bytes: int = 150 * 1024 * 1024
    login_account_burst: PositiveInt = 6
    login_address_burst: PositiveInt = 40
    member_uploads_pending: PositiveInt = 10
    member_uploads_per_hour: PositiveInt = 60
    member_upload_bytes_per_hour: PositiveInt = 2 * 1024**3
    # Optional URL of the separate audiobook server (e.g. Audiobookshelf); audio
    # uploads are rejected with a pointer to it. See docs/design/32-audiobooks.md.
    audiobook_service_url: str = ""
    metadata_providers: list[str] = [
        "ebook_server.core.identification.OpenLibraryMetadataProvider",
    ]
    metadata_user_agent: str = DEFAULT_METADATA_USER_AGENT
    # Hardcover.app (opt-in): also add
    # "ebook_server.core.hardcover_provider.HardcoverMetadataProvider" to metadata_providers.
    hardcover_api_token: SecretStr = SecretStr("")
    hardcover_timeout_seconds: float = 10.0
    # Google Books (opt-in): also add
    # "ebook_server.core.metadata_providers.GoogleBooksMetadataProvider" to metadata_providers.
    google_books_api_key: SecretStr = SecretStr("")
    # Client-side request pacing per metadata provider_id (requests/second; <= 0 disables).
    # Providers not listed use metadata_rate_limit_default. Shared across worker processes
    # through Redis when redis_url is set, otherwise enforced per process.
    metadata_rate_limits: dict[str, float] = {"openlibrary": 1.0}
    metadata_rate_limit_default: float = 1.0
    metadata_rate_limit_max_wait_seconds: float = 60.0
    metadata_provider_budgets: dict[str, ProviderBudget] = {}
    # Provider lookup costs (#220, docs/intake-evaluation.md): wall-clock budget per
    # provider, circuit breaker after repeated failures, reuse of identical queries
    # (0 disables), and stopping early once a provider confirms the source ISBN.
    metadata_provider_timeout_seconds: float = 20.0
    metadata_provider_breaker_failures: int = 3
    metadata_provider_breaker_cooldown_seconds: float = 120.0
    metadata_provider_cache_seconds: float = 900.0
    identification_early_exit: bool = True
    # Additive score weights; title + author alone stay below auto-accept by design.
    identification_title_weight: float = 0.55
    identification_author_weight: float = 0.3
    identification_sibling_bonus: float = 0.35
    identification_auto_accept: float = 0.86
    identification_review: float = 0.55
    # Exact-title + strong-author rule for matches without ISBN confirmation
    # (docs/metadata-providers.md).
    identification_strong_match_enabled: bool = True
    identification_strong_match_min_title: float = 1.0
    identification_strong_match_min_author: float = 0.9
    identification_strong_match_tie_margin: float = 0.05
    identification_strong_match_year_tolerance: int = 2
    # Candidates within this score margin of the best one count as tied for auto-accept.
    identification_tie_margin: float = 0.02
    identification_work_isbn_bonus: float = 0.3
    # Pre-fill the review of a file no provider record fits from its agreeing independent
    # local evidence (a suggestion only: local consensus never accepts a book).
    identification_local_consensus: bool = True
    # Extra file-publisher values that name a converter, tool or site rather than a
    # publisher; added to identification.DEFAULT_IGNORED_PUBLISHERS (JSON list via env).
    identification_ignored_publishers: list[str] = []
    review_queue_page_size: int = 50
    review_batch_min_score: float = 0.75
    review_batch_ambiguity_margin: float = 0.05
    review_batch_max_tasks: int = 100
    # Reading time after which a book counts as started and appears under
    # "Continue reading" on the start page (#260).
    reading_min_seconds: int = 300
    ocr_service_url: str = "http://localhost:8020"
    ocr_request_timeout: float = 30.0
    ocr_max_attempts: int = 40
    ocr_poll_interval_seconds: float = 0.2
    # Optional tuning knobs; None means "use the module default" (see jobs.tunable_setting).
    ocr_poll_deadline_seconds: float | None = None
    ocr_poll_interval_start_seconds: float | None = None
    ocr_poll_interval_max_seconds: float | None = None
    ocr_submit_timeout: float | None = None
    ocr_job_timeout_seconds: int | None = None
    converter_timeout_seconds: int | None = None
    converter_max_diagnostic_bytes: int = Field(default=1024 * 1024, gt=0)
    converter_max_output_bytes: int = Field(default=1024**3, gt=0)
    converter_max_scratch_bytes: int = Field(default=4 * 1024**3, gt=0)
    converter_address_space_bytes: int | None = Field(default=None, gt=0)
    # Optional quota-backed local scratch filesystem; must already exist.
    converter_scratch_root: str = ""
    # Local LLM as an identification signal (#26). Off by default; see
    # docs/metadata-providers.md.
    # The service must be a loopback/private address or listed in llm_allowed_hosts.
    llm_enabled: bool = False
    llm_service_url: str = "http://127.0.0.1:11434"
    llm_model: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_allowed_hosts: list[str] = []
    llm_request_timeout: float = 60.0
    llm_max_tokens: int = 512
    llm_text_sample_chars: int = 4000
    llm_queue_name: str = "llm"
    llm_job_timeout_seconds: int = 300
    # Automatic (fallback) requests per source location and rolling 24 hours; 0 disables
    # the automatic trigger. Reviewer requests are not counted against it.
    llm_daily_cap: int = 200
    secure_ssl_redirect: bool = False
    secure_hsts_seconds: int = 0
    secure_hsts_include_subdomains: bool = True
    secure_hsts_preload: bool = False
    secure_proxy_ssl_header: bool = False
    session_cookie_secure: bool = False
    csrf_cookie_secure: bool = False
    csrf_trusted_origins: list[str] = []
    scantailor_event_stream_interval_seconds: float = 1.0
    scantailor_event_stream_max_events: int = 45
    # Free space the scan storage volume must keep before a ScanTailor stage save is
    # accepted (#204); below it the editor says "disk almost full". 0 disables.
    scantailor_min_free_bytes: int = 1024 * 1024 * 1024
    # Contribution recognition (#27, docs/contributions.md). Off by default; the
    # leaderboard additionally needs its own flag and each member's opt-in.
    contributions_enabled: bool = False
    leaderboard_enabled: bool = False
    contributions_daily_soft_cap: float = 50.0
    contributions_retention_months: int = 24
    contributions_season: Literal["month", "quarter"] = "month"
    # Metadata corrections (#251): saves of one book within this window count once, and
    # restoring the old value within the revert period claws the points back.
    contributions_metadata_edit_window_minutes: int = 10
    contributions_metadata_revert_days: int = 30
    # Deprecated, ignored (#195): Page Split was removed, every image is one page.
    # Kept only so existing .env files that still set them keep loading.
    scan_default_capture_layout: str = ""
    scan_spread_scanner_ids: list[str] = []
    # Scanner device API v1 (/api/scanner/v1/, libreflip contract §7.2, #125). There is
    # one scanner with one key; this is the key's SHA-256 as lowercase hex (generate it
    # with manage.py generate_scanner_key). Empty disables the API (every request 503).
    # The public base URL builds portal links handed to the scanner; production requires
    # it (https://) only while the scanner API is enabled.
    scanner_api_key_sha256: str = ""
    public_base_url: str = ""
    scanner_max_image_bytes: int = 50 * 1024 * 1024
    scanner_max_opf_bytes: int = 1024 * 1024

    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_prefix="BOOK_SCANNER_",
    )

    @model_validator(mode="before")
    @classmethod
    def ignore_retired_contribution_setting(cls, data: Any) -> Any:
        # Older deployments can still have this key in their dotenv file.
        if isinstance(data, dict):
            data.pop("book_scanner_contributions_hold_days", None)
        return data

    @model_validator(mode="after")
    def validate_scanner_api(self) -> Settings:
        errors: list[str] = []
        self.scanner_api_key_sha256 = self.scanner_api_key_sha256.strip().lower()
        if self.scanner_api_key_sha256 and not SCANNER_KEY_SHA256_PATTERN.match(
            self.scanner_api_key_sha256
        ):
            errors.append("scanner_api_key_sha256 must be 64 hex characters (a SHA-256)")
        if self.scanner_max_image_bytes <= 0:
            errors.append("scanner_max_image_bytes must be positive")
        if self.scanner_max_opf_bytes <= 0:
            errors.append("scanner_max_opf_bytes must be positive")
        if self.public_base_url.strip():
            parsed = urlparse(self.public_base_url.strip())
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                errors.append("public_base_url must be an absolute http(s):// URL")
            elif parsed.query or parsed.fragment:
                errors.append("public_base_url must not carry a query or fragment")
        if errors:
            raise ValueError("invalid scanner API configuration: " + "; ".join(errors))
        return self

    @model_validator(mode="after")
    def validate_production_safety(self) -> Settings:
        if self.environment != "production":
            return self
        errors: list[str] = []
        # The scanner API is opt-in: deployments without a scanner key need no public
        # base URL. Once a key is configured, portal links must be https://.
        public_base_url = urlparse(self.public_base_url.strip())
        if (self.scanner_api_key_sha256 or self.public_base_url.strip()) and (
            public_base_url.scheme != "https" or not public_base_url.hostname
        ):
            errors.append(
                "public_base_url must be set to an https:// URL when the scanner API is"
                " enabled (scanner_api_key_sha256 is set)"
            )
        if self.secret_key.get_secret_value() == DEV_SECRET_KEY:
            errors.append("secret_key must be changed")
        if not self.allowed_hosts or "*" in self.allowed_hosts:
            errors.append("allowed_hosts must explicitly name production hosts")
        database_url = self.database_url or self.default_database_url
        if database_url.startswith("sqlite"):
            errors.append("PostgreSQL database_url is required")
        if not self.redis_url:
            errors.append("redis_url is required for asynchronous work")
        if self.ldap_mode not in {"ldap", "local"}:
            errors.append("ldap_mode must be 'ldap' or 'local'")
        if self.ldap_mode == "ldap":
            parsed_uri = urlparse(self.ldap_server_uri.strip())
            if parsed_uri.scheme not in {"ldap", "ldaps"} or not parsed_uri.hostname:
                errors.append("ldap_server_uri must be an ldap:// or ldaps:// URI")
            if not (self.ldap_user_dn_template.strip() or self.ldap_user_search_base.strip()):
                errors.append("ldap_user_dn_template or ldap_user_search_base is required")
            if self.ldap_start_tls and parsed_uri.scheme == "ldaps":
                errors.append("ldap_start_tls cannot be combined with an ldaps:// URI")
            if self.ldap_ca_file and not Path(self.ldap_ca_file).is_file():
                errors.append("ldap_ca_file does not exist")
            if self.ldap_user_dn_template and "{username}" not in self.ldap_user_dn_template:
                errors.append("ldap_user_dn_template must contain {username}")
        if not self.secure_ssl_redirect:
            errors.append("secure_ssl_redirect must be enabled")
        if not self.session_cookie_secure or not self.csrf_cookie_secure:
            errors.append("secure session and CSRF cookies must be enabled")
        if self.secure_hsts_seconds <= 0:
            errors.append("secure_hsts_seconds must be positive")
        if self.metrics_enabled and not self.metrics_bearer_token.get_secret_value():
            errors.append("metrics_bearer_token is required when metrics are enabled")
        if errors:
            raise ValueError("unsafe production configuration: " + "; ".join(errors))
        return self


settings = Settings()

if settings.secure_ssl_redirect and not settings.secure_proxy_ssl_header:
    logging.getLogger(__name__).warning(
        "SECURE_SSL_REDIRECT is enabled but secure_proxy_ssl_header is off: behind a "
        "TLS-terminating reverse proxy every request looks like plain HTTP and will "
        "redirect forever. Set BOOK_SCANNER_SECURE_PROXY_SSL_HEADER=true if the proxy "
        "sends X-Forwarded-Proto.",
    )


SECRET_KEY = settings.secret_key.get_secret_value()
DEBUG = settings.debug

ALLOWED_HOSTS = settings.allowed_hosts
ROOT_URLCONF = "ebook_server.urls"
WSGI_APPLICATION = "ebook_server.wsgi.application"
ASGI_APPLICATION = "ebook_server.asgi.application"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Full-text search, trigram lookups and GIN indexes for the library (#28).
    "django.contrib.postgres",
    "rest_framework",
    "ebook_server.core",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # The scanner key is refused outside /api/scanner/v1/ before any session is loaded.
    "ebook_server.core.middleware.ScannerKeyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "ebook_server.core.middleware.LocalBanMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.locale.LocaleMiddleware",
]

AUTHENTICATION_BACKENDS = [
    "ebook_server.core.auth.LdapBackend",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "ebook_server.core.contributions_views.contribution_flags",
            ]
        },
    }
]


def disable_postgres_jit(database: MutableMapping[str, Any], *, jit: bool) -> None:
    """Turn PostgreSQL JIT off for this connection unless `jit` (#259).

    Sent as a session setting in the startup packet (libpq `options`), appended to
    any options the database URL already sets. Other engines are left alone.
    """
    if jit or database.get("ENGINE") != "django.db.backends.postgresql":
        return
    options = database.setdefault("OPTIONS", {})
    existing = str(options.get("options", "")).strip()
    if "jit=" not in existing:
        options["options"] = f"{existing} -c jit=off".strip()


DATABASES = {
    "default": dj_database_url.parse(
        settings.database_url or settings.default_database_url,
        # Django's per-request ASGI threads need to release their connections.
        conn_max_age=0,
    )
}
disable_postgres_jit(cast(dict[str, Any], DATABASES["default"]), jit=settings.database_jit)

AUTH_PASSWORD_VALIDATORS: list[dict[str, str]] = []

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/library/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

APP_DATA_DIR = Path(settings.storage_root)
# The one attached storage: a writable network share mounted on the VM. It holds the
# archive (copied/moved/uploaded originals plus every derived artifact: conversions,
# covers, OCR output), scan artifacts and upload staging. The VM disk keeps only the
# database, Redis and caches. Files indexed in place are read from their own
# read-only StorageLocation and are never copied here.
# The archive root is APP_DATA_DIR / BOOK_SCANNER_ARCHIVE_DIRNAME. It is deliberately
# not separately configurable: keeping it under the storage root keeps it behind the
# mount/sentinel check, and renaming it would orphan every archived artifact.
BOOK_SCANNER_ARCHIVE_DIRNAME = "library-artifacts"
# Folder layout inside the archive. Changing it applies to newly archived files only;
# existing files stay where they are until an admin runs a reorganize.
BOOK_SCANNER_ARCHIVE_LAYOUT = settings.archive_layout
# A derived, Calibre-compatible metadata.opf in each book folder (book-scoped layouts
# only; never on read-only, indexed-in-place locations). See core.book_opf.
BOOK_SCANNER_WRITE_BOOK_OPF = settings.write_book_opf
STORAGE_REQUIRE_EXISTING_ROOT = settings.storage_require_existing_root
STORAGE_SENTINEL_FILE = settings.storage_sentinel_file
BOOK_SCANNER_STORAGE_MIN_FREE_BYTES = settings.storage_min_free_bytes
if settings.environment != "production" and STORAGE_REQUIRE_EXISTING_ROOT:
    # Development convenience only: production must never create the root itself,
    # because that is how an unmounted share silently fills the local disk.
    try:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
BOOK_SCANNER_SOURCE_MIN_AGE_SECONDS = settings.source_min_age_seconds
BOOK_SCANNER_INGEST_MAX_AUTO_ATTEMPTS = settings.ingest_max_auto_attempts
BOOK_SCANNER_INGEST_BATCH_SIZE = settings.ingest_batch_size
BOOK_SCANNER_INGEST_MAX_PER_HOUR = settings.ingest_max_per_hour
BOOK_SCANNER_INGEST_LEASE_SECONDS = settings.ingest_lease_seconds
BOOK_SCANNER_SIDECAR_COVERS_ENABLED = settings.sidecar_covers_enabled
BOOK_SCANNER_COVER_THUMBNAIL_ROOT = settings.cover_thumbnail_root
BOOK_SCANNER_COVER_THUMBNAIL_ACCEL_PREFIX = settings.cover_thumbnail_accel_prefix
BOOK_SCANNER_SCAN_ARTIFACT_ACCEL_PREFIX = settings.scan_artifact_accel_prefix
BOOK_SCANNER_COVER_THUMBNAIL_GC_GRACE_SECONDS = max(settings.cover_thumbnail_gc_grace_seconds, 0)
BOOK_SCANNER_MULTIPART_DETECTION = settings.multipart_detection
BOOK_SCANNER_SIDECAR_METADATA_ENABLED = settings.sidecar_metadata_enabled
# An empty value (e.g. a blank line in .env) means "use the default", never a blank UA.
BOOK_SCANNER_METADATA_USER_AGENT = (
    settings.metadata_user_agent.strip() or DEFAULT_METADATA_USER_AGENT
)
BOOK_SCANNER_METADATA_RATE_LIMITS = settings.metadata_rate_limits
BOOK_SCANNER_METADATA_RATE_LIMIT_DEFAULT = settings.metadata_rate_limit_default
BOOK_SCANNER_METADATA_RATE_LIMIT_MAX_WAIT_SECONDS = settings.metadata_rate_limit_max_wait_seconds
BOOK_SCANNER_METADATA_PROVIDER_BUDGETS = settings.metadata_provider_budgets
BOOK_SCANNER_METADATA_PROVIDER_TIMEOUT_SECONDS = settings.metadata_provider_timeout_seconds
BOOK_SCANNER_METADATA_PROVIDER_BREAKER_FAILURES = settings.metadata_provider_breaker_failures
BOOK_SCANNER_METADATA_PROVIDER_BREAKER_COOLDOWN_SECONDS = (
    settings.metadata_provider_breaker_cooldown_seconds
)
BOOK_SCANNER_METADATA_PROVIDER_CACHE_SECONDS = settings.metadata_provider_cache_seconds
BOOK_SCANNER_IDENTIFICATION_EARLY_EXIT = settings.identification_early_exit
BOOK_SCANNER_IDENTIFICATION_TITLE_WEIGHT = settings.identification_title_weight
BOOK_SCANNER_IDENTIFICATION_AUTHOR_WEIGHT = settings.identification_author_weight
BOOK_SCANNER_QUEUE_URL = settings.redis_url
BOOK_SCANNER_QUEUE_NAME = settings.queue_name
BOOK_SCANNER_QUEUE_JOB_TIMEOUT_SECONDS = settings.queue_job_timeout_seconds
BOOK_SCANNER_QUEUE_RESULT_TTL_SECONDS = settings.queue_result_ttl_seconds
BOOK_SCANNER_QUEUE_FAILURE_TTL_SECONDS = settings.queue_failure_ttl_seconds
BOOK_SCANNER_QUEUE_RETRY_MAX = settings.queue_retry_max
BOOK_SCANNER_QUEUE_RETRY_INTERVALS = settings.queue_retry_intervals
BOOK_SCANNER_METADATA_QUEUE_NAME = settings.metadata_queue_name
BOOK_SCANNER_INTERACTIVE_QUEUE_NAME = settings.interactive_queue_name
BOOK_SCANNER_SCAN_METADATA_COMPLETION = settings.scan_metadata_completion
BOOK_SCANNER_LDAP_MODE = settings.ldap_mode
BOOK_SCANNER_LDAP_SERVER_URI = settings.ldap_server_uri
BOOK_SCANNER_LDAP_USER_DN_TEMPLATE = settings.ldap_user_dn_template
BOOK_SCANNER_LDAP_USER_SEARCH_BASE = settings.ldap_user_search_base
BOOK_SCANNER_LDAP_USER_SEARCH_FILTER = settings.ldap_user_search_filter
BOOK_SCANNER_LDAP_SERVICE_BIND_DN = settings.ldap_service_bind_dn
BOOK_SCANNER_LDAP_SERVICE_BIND_PASSWORD = settings.ldap_service_bind_password.get_secret_value()
BOOK_SCANNER_LDAP_EMAIL_ATTRIBUTE = settings.ldap_email_attribute
BOOK_SCANNER_LDAP_CONNECT_TIMEOUT = settings.ldap_connect_timeout
BOOK_SCANNER_LDAP_START_TLS = settings.ldap_start_tls
BOOK_SCANNER_LDAP_CA_FILE = settings.ldap_ca_file
BOOK_SCANNER_LDAP_TLS_REQUIRE_CERT = settings.ldap_tls_require_cert
BOOK_SCANNER_LDAP_USERNAME_ATTRIBUTE = settings.ldap_username_attribute
BOOK_SCANNER_MAX_UPLOAD_BYTES = settings.max_upload_bytes
BOOK_SCANNER_LOGIN_ACCOUNT_BURST = settings.login_account_burst
BOOK_SCANNER_LOGIN_ADDRESS_BURST = settings.login_address_burst
BOOK_SCANNER_MEMBER_UPLOADS_PENDING = settings.member_uploads_pending
BOOK_SCANNER_MEMBER_UPLOADS_PER_HOUR = settings.member_uploads_per_hour
BOOK_SCANNER_MEMBER_UPLOAD_BYTES_PER_HOUR = settings.member_upload_bytes_per_hour
BOOK_SCANNER_AUDIOBOOK_SERVICE_URL = settings.audiobook_service_url
BOOK_SCANNER_METADATA_PROVIDERS = settings.metadata_providers
BOOK_SCANNER_HARDCOVER_API_TOKEN = settings.hardcover_api_token.get_secret_value()
BOOK_SCANNER_HARDCOVER_TIMEOUT_SECONDS = settings.hardcover_timeout_seconds
BOOK_SCANNER_GOOGLE_BOOKS_API_KEY = settings.google_books_api_key.get_secret_value()
BOOK_SCANNER_IDENTIFICATION_SIBLING_BONUS = settings.identification_sibling_bonus
BOOK_SCANNER_IDENTIFICATION_AUTO_ACCEPT = settings.identification_auto_accept
BOOK_SCANNER_IDENTIFICATION_REVIEW = settings.identification_review
BOOK_SCANNER_IDENTIFICATION_STRONG_MATCH_ENABLED = settings.identification_strong_match_enabled
BOOK_SCANNER_IDENTIFICATION_STRONG_MATCH_MIN_TITLE = settings.identification_strong_match_min_title
BOOK_SCANNER_IDENTIFICATION_STRONG_MATCH_MIN_AUTHOR = (
    settings.identification_strong_match_min_author
)
BOOK_SCANNER_IDENTIFICATION_STRONG_MATCH_TIE_MARGIN = (
    settings.identification_strong_match_tie_margin
)
BOOK_SCANNER_IDENTIFICATION_STRONG_MATCH_YEAR_TOLERANCE = (
    settings.identification_strong_match_year_tolerance
)
BOOK_SCANNER_IDENTIFICATION_TIE_MARGIN = settings.identification_tie_margin
BOOK_SCANNER_IDENTIFICATION_WORK_ISBN_BONUS = settings.identification_work_isbn_bonus
BOOK_SCANNER_IDENTIFICATION_LOCAL_CONSENSUS = settings.identification_local_consensus
BOOK_SCANNER_IDENTIFICATION_IGNORED_PUBLISHERS = settings.identification_ignored_publishers
BOOK_SCANNER_REVIEW_QUEUE_PAGE_SIZE = settings.review_queue_page_size
BOOK_SCANNER_REVIEW_BATCH_MIN_SCORE = settings.review_batch_min_score
BOOK_SCANNER_REVIEW_BATCH_AMBIGUITY_MARGIN = settings.review_batch_ambiguity_margin
BOOK_SCANNER_REVIEW_BATCH_MAX_TASKS = settings.review_batch_max_tasks
BOOK_SCANNER_READING_MIN_SECONDS = settings.reading_min_seconds
BOOK_SCANNER_OCR_SERVICE_URL = settings.ocr_service_url
BOOK_SCANNER_OCR_REQUEST_TIMEOUT = settings.ocr_request_timeout
BOOK_SCANNER_OCR_MAX_ATTEMPTS = settings.ocr_max_attempts
BOOK_SCANNER_OCR_POLL_INTERVAL_SECONDS = settings.ocr_poll_interval_seconds
BOOK_SCANNER_OCR_POLL_DEADLINE_SECONDS = settings.ocr_poll_deadline_seconds
BOOK_SCANNER_OCR_POLL_INTERVAL_START_SECONDS = settings.ocr_poll_interval_start_seconds
BOOK_SCANNER_OCR_POLL_INTERVAL_MAX_SECONDS = settings.ocr_poll_interval_max_seconds
BOOK_SCANNER_OCR_SUBMIT_TIMEOUT = settings.ocr_submit_timeout
BOOK_SCANNER_OCR_JOB_TIMEOUT_SECONDS = settings.ocr_job_timeout_seconds
BOOK_SCANNER_CONVERTER_TIMEOUT_SECONDS = settings.converter_timeout_seconds
BOOK_SCANNER_CONVERTER_MAX_DIAGNOSTIC_BYTES = settings.converter_max_diagnostic_bytes
BOOK_SCANNER_CONVERTER_MAX_OUTPUT_BYTES = settings.converter_max_output_bytes
BOOK_SCANNER_CONVERTER_MAX_SCRATCH_BYTES = settings.converter_max_scratch_bytes
BOOK_SCANNER_CONVERTER_ADDRESS_SPACE_BYTES = settings.converter_address_space_bytes
BOOK_SCANNER_CONVERTER_SCRATCH_ROOT = settings.converter_scratch_root
BOOK_SCANNER_LLM_ENABLED = settings.llm_enabled
BOOK_SCANNER_LLM_SERVICE_URL = settings.llm_service_url
BOOK_SCANNER_LLM_MODEL = settings.llm_model
BOOK_SCANNER_LLM_API_KEY = settings.llm_api_key.get_secret_value()
BOOK_SCANNER_LLM_ALLOWED_HOSTS = settings.llm_allowed_hosts
BOOK_SCANNER_LLM_REQUEST_TIMEOUT = settings.llm_request_timeout
BOOK_SCANNER_LLM_MAX_TOKENS = settings.llm_max_tokens
BOOK_SCANNER_LLM_TEXT_SAMPLE_CHARS = settings.llm_text_sample_chars
BOOK_SCANNER_LLM_QUEUE_NAME = settings.llm_queue_name
BOOK_SCANNER_LLM_JOB_TIMEOUT_SECONDS = settings.llm_job_timeout_seconds
BOOK_SCANNER_LLM_DAILY_CAP = settings.llm_daily_cap
BOOK_SCANNER_METRICS_ENABLED = settings.metrics_enabled
BOOK_SCANNER_METRICS_BEARER_TOKEN = settings.metrics_bearer_token.get_secret_value()
SCANTAILOR_EVENT_STREAM_INTERVAL_SECONDS = settings.scantailor_event_stream_interval_seconds
SCANTAILOR_EVENT_STREAM_MAX_EVENTS = settings.scantailor_event_stream_max_events
BOOK_SCANNER_SCANTAILOR_MIN_FREE_BYTES = settings.scantailor_min_free_bytes
BOOK_SCANNER_CONTRIBUTIONS_ENABLED = settings.contributions_enabled
BOOK_SCANNER_LEADERBOARD_ENABLED = settings.leaderboard_enabled
BOOK_SCANNER_CONTRIBUTIONS_DAILY_SOFT_CAP = settings.contributions_daily_soft_cap
BOOK_SCANNER_CONTRIBUTIONS_RETENTION_MONTHS = settings.contributions_retention_months
BOOK_SCANNER_CONTRIBUTIONS_SEASON = settings.contributions_season
BOOK_SCANNER_CONTRIBUTIONS_METADATA_EDIT_WINDOW_MINUTES = (
    settings.contributions_metadata_edit_window_minutes
)
BOOK_SCANNER_CONTRIBUTIONS_METADATA_REVERT_DAYS = settings.contributions_metadata_revert_days
# Normalised to end in "/" so links are built as PUBLIC_BASE_URL + "j/<job_id>".
BOOK_SCANNER_PUBLIC_BASE_URL = (
    settings.public_base_url.strip().rstrip("/") + "/" if settings.public_base_url.strip() else ""
)
BOOK_SCANNER_SCANNER_API_KEY_SHA256 = settings.scanner_api_key_sha256
BOOK_SCANNER_SCANNER_MAX_IMAGE_BYTES = settings.scanner_max_image_bytes
BOOK_SCANNER_SCANNER_MAX_OPF_BYTES = settings.scanner_max_opf_bytes

SECURE_SSL_REDIRECT = settings.secure_ssl_redirect
SECURE_HSTS_SECONDS = settings.secure_hsts_seconds
SECURE_HSTS_INCLUDE_SUBDOMAINS = settings.secure_hsts_include_subdomains
SECURE_HSTS_PRELOAD = settings.secure_hsts_preload
SECURE_PROXY_SSL_HEADER = (
    ("HTTP_X_FORWARDED_PROTO", "https") if settings.secure_proxy_ssl_header else None
)
SESSION_COOKIE_SECURE = settings.session_cookie_secure
CSRF_COOKIE_SECURE = settings.csrf_cookie_secure
CSRF_TRUSTED_ORIGINS = settings.csrf_trusted_origins

_SHARED_LOG_PROCESSORS: list[Any] = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_logger_name,
    structlog.stdlib.add_log_level,
    structlog.processors.TimeStamper(fmt="iso", utc=True),
]
structlog.configure(
    processors=[
        *_SHARED_LOG_PROCESSORS,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": structlog.stdlib.ProcessorFormatter,
            "foreign_pre_chain": _SHARED_LOG_PROCESSORS,
            "processors": [
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.JSONRenderer(),
            ],
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": settings.log_level,
    },
    "loggers": {
        "pikepdf": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}
