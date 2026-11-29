# Hackerspace E-Book Server

A Django-based shared e-book library and physical-book processing pipeline. The
application keeps canonical bibliographic `Book` records separate from stored
`FileVariant` artifacts, authenticates against LDAP (or local accounts while LDAP
is turned off), and coordinates ingestion,
conversion, scanning, ScanTailor-style image processing, and remote OCR through
persistent jobs.

## Development setup

Requirements:

- Python 3.13
- Node.js 22.12 or newer (for ScanTailor-Web frontend changes)
- [uv](https://docs.astral.sh/uv/)
- Docker with the Compose plugin and `curl` (for infrastructure integration tests)
- Playwright Chromium (`npx playwright install chromium`) for browser acceptance
- EGL/OpenGL and XCB runtime libraries required by headless Calibre PDF output
- PostgreSQL and Redis for a production-like environment
- optional conversion binaries such as Calibre (`ebook-convert`) and Pandoc

Install and verify the project:

```bash
uv sync --frozen
uv run python manage.py migrate
uv run python manage.py check
uv run pytest -q
uv run mypy src tests
uv run ruff check .
uv run pip-audit --skip-editable
npm ci
npm run check
npm test
npm run build
```

Development defaults use SQLite, local artifact storage, synchronous jobs, and
the explicit `stub` LDAP mode. Copy `.env.example` to `.env` and configure
PostgreSQL, Redis, storage, and authentication before exercising production-like
behavior. `.env.example` defaults to `BOOK_SCANNER_LDAP_MODE=local` (LDAP turned
off); create accounts with `uv run python manage.py set_local_password <username>
[--admin]`. See the operations guide for switching to `ldap`.

Run the infrastructure suite against ephemeral, digest-pinned PostgreSQL, Redis,
and seeded OpenLDAP containers:

```bash
./scripts/run_infrastructure_tests.sh
```

The runner applies all migrations to PostgreSQL, exercises a live LDAP
search-and-bind, starts real RQ workers against Redis, converts a member-requested
TXT and structured HTML files to downloadable EPUBs with a checksum-verified official Pandoc release,
converts a generated EPUB to validated PDF and MOBI variants with a
checksum-verified official Calibre release, round-trips both formats back to
EPUB while checking metadata and readable text preservation,
streams authenticated ScanTailor events through pinned Nginx and a separate
Uvicorn ASGI process, and drives two real LDAP member sessions through a
concurrent ScanTailor edit. The Chromium scenario uploads a synthetic page and
verifies that a stale editor receives a visible conflict instead of overwriting
the latest revision. A second Chromium scenario drives a synthetic physical book
through every ScanTailor stage, a rescan and downstream invalidation, provider
review, queued finalization, a separate HTTP OCR contract service, canonical
search, and authenticated OCR-result download. The runner also checks dependency
readiness and removes its containers on exit. Its known credentials and
high-numbered ports are isolated test fixtures, not deployment defaults.

Run the web process and an RQ worker:

```bash
uv run python manage.py runserver
uv run rq worker --with-scheduler --config ebook_server.rq_settings --url redis://localhost:6379/0 metadata interactive ebook-server
```

`--with-scheduler` is required: job retries use delays, and in rq 2.x a delayed
retry is only re-queued by a worker started with a scheduler. Run it on at least
one worker. (Without it the app falls back to immediate retries and logs
`rq_scheduler_not_running_retries_immediate`.) If a worker is killed mid-job,
run `uv run python manage.py recover_stale_jobs` (dry run) and add `--apply`;
see `docs/operations.md`.

The worker applies a 30-minute default job timeout, bounded result retention,
and configured retry intervals. Slow work must not use the no-Redis development
fallback in a deployed environment; production configuration validation requires
Redis.

`runserver` is for local development only, and serves `/static/` itself only
when `BOOK_SCANNER_DEBUG=true`. Production web processes should serve
`ebook_server.asgi:application` through an ASGI server so ScanTailor live event
streams do not tie up WSGI threads. The repository includes Uvicorn, which does
**not** serve static files: run `uv run python manage.py collectstatic --noinput`
and let the reverse proxy serve the result. The operations guide covers the
static-file step, reverse-proxy requirements, example `systemd` units
(`deploy/systemd/`), and the settings needed for a plain-HTTP test/lab install
(`BOOK_SCANNER_ENVIRONMENT=development`, `ALLOWED_HOSTS`, CSRF trusted origins).

## Main workflows

- `/accounts/login/` — member sign-in (local accounts or LDAP)
- `/library/` — member landing page and recent additions
- `/library/books/?view=html` — canonical metadata search and browse UI
- `/imports/upload/` — authenticated upload into the common intake pipeline
- `/reviews/?view=html` — low-confidence metadata review queue
- `/review-identifications/<job-id>/` — durable repeat metadata-search status
- `/scan/jobs/?view=html` — scanner jobs and page capture
- `/scan/jobs/<id>/editor/` — ScanTailor editor: per-page processing, rescan requests and finish
  (`/scan/jobs/<id>/workspace/?view=html`, the retired job overview, redirects here)
- `/scan/jobs/<id>/identify/` — queue public metadata lookup for an unlinked scan
- `/scan-identifications/<job-id>/` — durable scan-identification status
- `/scan/jobs/<id>/finish/` — queue scan packaging and optional OCR
- `/scan-finalizations/<job-id>/` — durable scan-finalization status
- `/healthz/` and `/healthz/dependencies/` — liveness/readiness
- `/metrics/` — bearer-protected Prometheus metrics
- `/admin/` — Django administration for application operators

Workflow routes return JSON to API clients and HTML to browsers through content
negotiation. Rendered-page and form tests protect the browser workflows in CI.
Normal intake accepts EPUB, MOBI, AZW, AZW3, PRC, RTF, PDF, TXT, HTML, FB2, DjVu,
CBZ, and CBR. Each
format receives signature/container validation before metadata parsing, and every
file still goes through external bibliographic verification. EPUB, PDF, and CBZ
imports generate bounded normalized front covers when one can be extracted safely.

Artifacts are never addressed by request-supplied absolute paths. Library and
scan data live below the configured storage root and are intentionally ignored by
Git. Originals and page versions are preserved; derived variants record lineage.
Scan finalization requires processed output for every page by default and runs in
the worker queue in production.

## Operations

See [docs/operations.md](docs/operations.md) for production configuration,
LDAP modes, network mounts, worker operation, consistency verification, and
security boundaries. Nginx streaming-proxy, systemd service, Prometheus
alert/scrape, and provisioned Grafana examples live in `deploy/`. Architecture and protocol
documents live in `docs/`, while the sprint specifications remain the
authoritative feature requirements.

## Current maturity

The digital library has CI coverage for LDAP login, upload, bibliographic review,
search, conversion and authenticated download. Release acceptance on the hackerspace
mount and services is tracked in [#162](https://github.com/SasquatchPDX/c-base_book-scanner/issues/162).
The physical-book workflow has a separate milestone. The browser pipeline uses
synthetic scans and an OCR fixture. A device-to-download run on the scanner and
an accuracy run on the AI server remain open.

See the [release evidence table](docs/sprint_progress.md#release-evidence) for
the tested revision, outstanding checks and links to the owning issues.
[Sprint019](Sprint019.md) and [Sprint020](Sprint020.md) describe the requirements.

## Licence

This project is licensed under the GNU General Public License, version 3 or (at
your option) any later version (`GPL-3.0-or-later`); see [LICENSE](LICENSE).

ScanTailor-Web ports algorithms from [Scan Tailor](https://github.com/scantailor/scantailor)
(GPL-3.0-or-later, copyright Joseph Artsimovich and contributors). Ported or derived
modules carry a header naming their upstream files, and
[docs/third-party/scantailor-port.md](docs/third-party/scantailor-port.md) tracks every
upstream file, its counterpart here and any divergence.
