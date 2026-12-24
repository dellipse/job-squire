# Changelog

All notable changes to Job Squire are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows the `VERSION` file at the repo root, rendered two ways for two
targets: the app/Docker image tag as `<VERSION>-<build-sha>` (shown in the app
footer) and the `job-squire-cli` package as `<VERSION>+<build-sha>` (PEP 440). See
`docs/job-squire-cli.md` ("Versioning").

## [Unreleased]

### Changed

- Jooble jobs show **Search for this job** (a Jooble search for the title,
  company and location) on the job page and in email
  digests, because Jooble's site often blocks its own links. The Jooble link is still on the
  job page.
- The Jobs page now sorts by fit score (highest first), then date added (newest first).
  Unscored jobs come last.

### Fixed

- **Connecting Claude stalled on Authorize:** the consent page's security policy blocked the
  redirect back to the client. It now allows the registered redirect address.
- Connector directions match claude.ai's current Connectors page.
- **Test connection failed on reasoning models** (for example Nemotron): the 16-token reply
  limit left no room for an answer. The test limit is now 1024, and an empty reply is reported clearly.
- **Reasoning models returned no job scores:** they spent the whole reply limit thinking.
  OpenRouter calls now allow 16,000 tokens and wait up to 150 seconds, other providers retry once
  with a larger limit when a reply is cut off, and unscored jobs are counted as failures.

### Added

- **Part-time search**: choose full-time, part-time or either under Settings → Search, with optional
  weekly hours, availability and minimum hourly pay that AI scoring and kits take into account.
- Jobs have an **employment type**, shown on the job list and detail pages, filterable, editable and
  included in the CSV export. It comes from the job board or the title, and is "Unknown" otherwise.

### Changed

- Adzuna is no longer described as free or recommended as a starter source; JSearch with Jooble is.

### Changed

- The application kit's **salary floor is optional** and no longer defaults to $60,000. Upgrading
  clears a stored value of 60000 once; re-enter it under Settings → Application Kit to keep it.
- Jobs with the same company and title are now duplicates only when they are in the same city (or
  either location is blank).

### Fixed

- Claude's `get_kit_instructions` tool returned unfilled `%%...%%` placeholders instead of the
  salary floor and candidate location.
- USAJOBS pay now shows its period, so hourly rates no longer read as tiny yearly salaries.

### Added

- **Company watchlist** on Settings → Sources: follow airlines, aviation companies and any
  Greenhouse, Lever, Ashby or Workday careers page. Employers that block automated access are
  listed with a link and included in Claude searches instead.
- Two job sources: **Himalayas** (remote jobs, no key) and **JSearch** (keyword and location
  search; free tier of 200 requests a month, run once a day by default).
- **Set up daily search in Claude** on Settings → Search: creates a Claude scheduled task that
  searches Indeed and ZipRecruiter and saves new postings through the MCP connector.
- **Connect with OpenRouter** on the AI Providers card: sign in and approve, and the API key is
  saved without copying it (OAuth PKCE).

### Security

- Upgrade busybox, busybox-binsh and ssl_client in the Docker image to pick up fixes for
  CVE-2026-38754, CVE-2026-124747 and CVE-2026-140044.
- The Docker image no longer ships pip. The venv's pip and Alpine's `py3-pip` are installed,
  used to build the venv, and uninstalled within the same image layer, and the build fails if
  either is still importable. Nothing at runtime used pip, but it carried its own vendored
  msgpack, setuptools and urllib3, which accounted for every remaining `.trivyignore` entry (eight
  CVEs); those entries are removed, so a future finding in those packages would surface instead
  of being silently ignored.

### Fixed

- Jobicy results lost every salary because the API's salary field names changed. The adapter now
  reads them and uses Jobicy's current endpoint.
- Adzuna and Jooble were sent the search radius in miles, but both read kilometres.
- Adzuna's supported-country list matches its API (adds BE, CH, ES, NZ; drops RU).
- The AI provider test button used retired default models for Gemini, Groq and Cerebras.
- Adzuna and Jobicy listings now carry the credit their terms require.
- The Muse is no longer enabled on new installs, since its bot protection rejects automated requests.
- ZipRecruiter is removed as a job source (its search API has been shut down), and GitHub Models as
  an AI provider (retired 2026-07-30). Saved GitHub Models providers are disabled at startup.

- `GET /jobs` could raise `TypeError: can't compare offset-naive and offset-aware
  datetimes` when computing the "stale" badge, since SQLite round-trips a
  `Job.updated_at`/`created_at` value as naive or tz-aware depending on exactly how
  it was written (surfaced building the 2026-09-08 audit's TEST-01 destructive-route
  tests, left open at the time). `_stale_cutoffs()` now builds aware UTC cutoffs and
  `jobs_list()`'s per-job comparisons normalize both sides before comparing.
- `job-squire remove` left an orphaned endpoint/token behind in the query group's local
  `mcp.json` config for any instance that had `configure --mcp-token`/`--endpoint` run
  against it (DEAD-05, 2026-09-08 audit — the fix was deferred at the time). `remove_instance()`
  now clears the removed instance's entry, reported as "MCP query config (endpoint/token)
  cleared." when there was one to clear.
- `job-squire create --image`/`restore --image`/`proxy --network`/`--timezone`/`dns duckdns
  --network`/`--timezone`/`dns cloudflare --network`/`--timezone` accepted the value with no
  validation (SEC-08 follow-up, 2026-09-08 audit — flagged at the time as having the same
  injection shape as the flags already fixed, but out of scope for that pass). A newline in
  `--image`/`--network` could smuggle an extra line into the generated `docker-compose.yml`;
  a double quote in `--timezone` could break out of its quoted YAML scalar. Now validated at
  the CLI boundary the same way the other flags already were.

### Changed

- Sunset the legacy `AIConfig.mode` and `auto_triage_enabled`/`auto_followup_enabled`/
  `auto_weekly_review_enabled` columns (QUAL-03, 2026-09-08 audit, now that a release has
  shipped since `api_enabled`/`mcp_enabled`/`AITaskConfig` superseded them): application
  code no longer reads or writes `mode`, and the worker's scheduled jobs no longer fall
  back to the legacy per-feature booleans — every task's `AITaskConfig.enabled` row is
  created on first boot after upgrade and consulted unconditionally from then on. The
  columns themselves, and the one-time migration that backfills them, are unchanged — no
  user-facing behavior change for anyone already running a recent version.

## [0.8.5] - 2026-10-29

### Fixed

- `job-squire-cli` on Windows: files holding secrets (instance data `.env`, backup archives, the
  SWAG compose file, certbot's `cloudflare.ini`, and the MCP query config with its bearer token)
  are now actually restricted to the current user. `chmod 0600` only toggles the read-only bit on
  Windows, so they previously kept their folder's ACL -- readable by every local user if the data
  root sat outside the user profile. New `ops/fileperms.py` replaces the ACL via `icacls`
  (inheritance off; full control for the current user's SID and SYSTEM only) and keeps
  `chmod 0600` elsewhere.
- `job-squire uninstall` on Windows now removes the CLI's `Scripts` directory from the User PATH
  that `bootstrap.ps1` added it to; previously only macOS/Linux rc-file PATH lines were cleaned up,
  leaving a stale Windows PATH entry behind.
- CLI tests now pass on Windows: permission checks assert the real ACL there, a macOS path
  assertion compares path parts instead of a `/`-joined string, and the rc-file symlink test is
  skipped on Windows (a macOS/Linux-only mechanism). `test-cross-platform` no longer runs with
  `continue-on-error`.

### Changed

- Re-audited every pinned or excluded dependency (2026-10-29):
  - `pydantic` 2.13.4 -> 2.14.1 with its matched `pydantic-core` 2.46.4 -> 2.50.1. The pair is
    still in Dependabot's ignore list (each pydantic release hard-pins one core version), so it
    keeps moving by hand, both halves in one commit.
  - Docker image: the venv setup line no longer installs `setuptools` or `msgpack`. Both were
    added after Trivy flagged them, but the flagged copies were pip's own vendored ones; nothing
    in `requirements.txt` depends on either, and Python 3.12+ `ensurepip` no longer installs
    setuptools. Removing them drops two unused packages from the image. The `.trivyignore`
    entries for pip's vendored copies stay (pip 26.2.2 still vendors msgpack 1.1.2, setuptools
    70.3.0, urllib3 2.7.0).
  - `job-squire-cli` minimum versions raised past known advisories: `cryptography>=49.0`
    (from 42.0), `mcp>=2.2.0` (from 2.0.0), `anyio>=4.14.2` (from 4.0), `httpx2>=2.12.0` (from
    2.5.0). All support the CLI's Python 3.11 floor; the CLI test suite passes at exactly these
    minimums.
- Code-scanning alerts from Trivy: `musl`/`musl-utils` are now upgraded at build time
  (CVE-2026-107891, fixed in 1.2.6-r3), and `.trivyignore` covers two more lower-severity CVEs in
  pip 26.2.2's vendored copies (CVE-2026-97688 urllib3, GHSA-xmj3-9gf7-h52w setuptools, the latter
  Windows-only).

## [0.8.4] - 2026-10-29

### Security

- Fixed catastrophic regex backtracking in the heuristic name redaction added in 0.8.2
  (`_CONTEXT_NAME_RE` in `app/privacy.py`). Three adjacent optional whitespace runs after a
  trigger phrase ("recruiter", "interviewer", ...) backtracked cubically when no name followed:
  ~2,000 spaces took 35s, and job descriptions ingested via MCP `add_jobs` or `/api/ingest` are
  not whitespace-collapsed, so one posting could stall triage or an MCP response. Each whitespace
  run is now bound to the token before it (linear time; same matches). Regression test added.
- Dependency bumps: `pypdf` 6.17.0 -> 6.21.4 (18 advisories: crafted-PDF hangs and memory
  exhaustion, reachable through resume upload), `Werkzeug` 3.1.8 -> 3.1.9 (PYSEC-2026-4312,
  `safe_join` Windows device names; Windows-only, not exploitable in the Linux image),
  `cryptography` 50.0.1 -> 50.0.2, `mcp` 2.2.0 -> 2.3.0. `pip-audit` is clean on the new set.
- eMudhra intermediate-CA key compromise (October 2026): `certifi`, previously an unpinned
  transitive dependency of `requests`, is now pinned at 2026.10.23, the first release without
  the emSign ECC Root CA - G3 / Root CA - C1 / ECC Root CA - C3 roots. Python and OpenSSL never
  consult browser revocation lists, so images built before this trusted those roots for every
  outbound AI-provider, job-board and web-search call. New `scripts/check_distrusted_roots.py`
  runs during the image build: it fails the build if certifi still trusts one of those roots and
  strips any from the system bundle (used by SMTP). emSign Root CA - G1 is kept, matching
  Mozilla's current decision.
- Docker image: `brotli-libs` (CVE-2026-111497, the Brotli decoder bug behind "Node2Shell"),
  `ca-certificates`/`ca-certificates-bundle`, and `python3` (CVE-2026-115557) are now upgraded
  explicitly at build time. This release also rebuilds the published image, which had not been
  rebuilt since 0.8.3 and so predated every October fix.
- Also folds in the rest of Dependabot's python-dependencies group (PR #79): `SQLAlchemy`
  2.0.52 -> 2.1.4, `Markdown` 3.10.3 -> 3.11, `uvicorn` 0.52.4 -> 0.54.0, and `ruff` 0.16.6 ->
  0.16.10 (dev). Full test suite passes with no SQLAlchemy deprecation warnings; SQLAlchemy 2.1.4
  ships cp314 musllinux wheels for both image architectures. Supersedes Dependabot PRs #79 and #80
  (#79 would have moved `pypdf` to 6.19.0, still short of the 6.21.x fixes).
- `.trivyignore` gains CVE-2026-114613 (msgpack) and CVE-2026-97687 / CVE-2026-97689 (urllib3):
  pip 26.2.2's own vendored copies (`pip/_vendor/msgpack` 1.1.2, `pip/_vendor/urllib3` 2.7.0),
  which failed the Trivy gate on the first image build after the changes above. pip runs only at
  build time; the top-level copies the app imports (msgpack 1.2.4, urllib3 2.8.0) scan clean, and
  the venv's msgpack floor is raised to 1.2.3 so ignoring the ID can't mask a runtime regression
  (#82).

### Changed

- CI: `github/codeql-action` 4.38.0 (#72, #73, #74), `docker/build-push-action` 7.4.0 (#75),
  `docker/setup-buildx-action` 4.4.1 (#76).

## [0.8.3] - 2026-09-09

### Fixed

- Full documentation accuracy audit: `CLAUDE.md` and `docs/code-reference.md` still described
  the pre-0.8.0 3-container/bind-mount topology and the pre-blueprint-split `main.py`; corrected
  to the real 1-container/3-process/named-volume model and rewrote the stale 36-row route table
  into seven accurate per-blueprint tables. MCP tool count was wrong everywhere it was stated
  (23, one place said 22) -- actual is 24; `save_resume_draft` was a real tool missing from every
  list, and a false "only the user account can authorize OAuth" claim is corrected (either
  account can). `docs/API-Reference.md`'s `add_jobs`/`save_analysis` response shapes and two enum
  value lists are corrected to match `models.py`. `docs/configuration.md`'s AI-provider type list
  was missing 5 of 12 real types; documented the per-task `AITaskConfig` provider assignment and
  two undocumented env vars (`AI_HTTP_TIMEOUT`, `AI_LOCAL_HTTP_TIMEOUT`). `docs/job-squire-cli.md`
  falsely called `update`/`backup`/`restore` "structural stubs" (all fully implemented); added the
  missing backup/restore mechanism section, the SEC-08/09/11 hardening, and the Podman rootless
  pasta-network path. Also fixes a real bug in `app/onboarding.py`: the Getting Started
  walkthrough's "AI will automatically score new jobs" claim was driven by a flag that didn't
  match what the worker actually gates auto-triage on, and could show even when auto-triage
  wasn't active.

## [0.8.2] - 2026-09-10

### Added

- Expanded AI-privacy redaction (`app/privacy.py`), all local regex/heuristic -- no ML/NER
  dependency:
  - `Interview.interviewer` now feeds known-value redaction; previously it was a free-text name
    invisible to redaction anywhere else it was mentioned (prep notes, follow-up drafts).
  - Two opt-out regex heuristics catch a person's name even when they were never entered as a
    Contact: a name directly following a trigger phrase ("interviewer", "hiring manager",
    "referred by", ...), and any two Title Case words where the first is a common English given
    name. Both share one toggle, `AIConfig.redact_heuristic_names` (AI tab -> Privacy), default on.
  - New always-on built-ins: a generic international phone pattern alongside the existing US-only
    one, and a credit-card-shaped pattern gated on a Luhn check so ordinary long numbers aren't
    swallowed.
  - Three new SPI coaching categories -- religion, sexual orientation, race/ethnicity -- anchored
    to first-person disclosure phrasing ("I am ...", "my faith is ...") so an employer name like
    "Catholic Charities" or an idiom like "Black Friday" isn't mistaken for a disclosure and
    stripped.
  - `docs/configuration.md`'s "Redaction scope" section documents all of the above.

### Changed

- The "Recruiters" nav tab and page title are now "Recruiters/Contacts" -- the page already covers
  non-recruiter contacts (hiring managers, networking contacts), not just recruiters.

## [0.8.1] - 2026-09-10

### Fixed

- `POST /settings/provider/<provider>/pull` ("Pull" on Settings -> Sources) ran the full
  provider search inline on the request thread. `search_provider()` throttles between search
  titles (60-120s per gap), so as few as 4 configured titles (3 throttle gaps) reliably exceeded
  gunicorn's 180s `--timeout` and got the worker killed mid-request, surfacing as a bare 500 --
  confirmed live in production, where it also left a `SearchRun` row stuck at "running" forever
  since the crash pre-empted its own error handling. Same class of bug REL-01 (2026-09-08 audit)
  already fixed for `job_prep_interview`/`ai_analyze`/the resume interview; this route wasn't in
  that audit's list. Moves it onto the same background-thread + poll pattern those use: the
  request now returns immediately, and the pull's progress/result is shown on the same
  task-status page those other actions already use.

## [0.8.0] - 2026-09-09

The 2026-09-08 pre-production security audit's full remediation pass -- every Critical/High
finding, the follow-up short- and long-term items, and the CI/release hardening it called for.
Also lands the `main.py` blueprint split, the MCP SDK 2.x migration, and routine dependency/CI
maintenance. No user-facing schema changes beyond the additive migrations noted below; every
route path is unchanged even where its Flask endpoint name moved.

### Security

- **SEC-01** (Critical): the MCP OAuth login page (`_AUTH_PAGE`) reflected several request values
  into HTML with no escaping -- a reflected-XSS path on internet-facing infrastructure. Every
  interpolation is now HTML-escaped, and every MCP response now carries CSP/X-Frame-Options/
  nosniff headers.
- **SEC-02**: `/oauth/authorize`'s consent screen now shows the requesting client's name and
  redirect host behind an explicit checkbox instead of an implicit any-client approval;
  `/oauth/register` is rate-limited per IP and capped.
- **SEC-03**: the Settings "MCP Connector" toggle (`mcp_enabled`) was UI-only -- it now actually
  gates the whole MCP surface (metadata, OAuth endpoints, `/mcp` under both auth methods).
- **SEC-04**: job/contact URLs are normalized to `http(s)`-only at `ingest_jobs()` and the MCP
  `add_contact` tool, closing a stored `javascript:` URL path.
- **SEC-05**: added `REMEMBER_COOKIE_SECURE`/`SAMESITE`/`DURATION`, plus a `User.session_token`
  stamp (rotated on password change) so a stolen remember-cookie or hijacked session dies
  immediately on rotation instead of staying valid indefinitely.
- **SEC-06**: the hand-rolled OAuth endpoints (`/oauth/register|authorize|token|revoke`) run
  outside FastMCP's transport-security middleware and needed their own hardening: request bodies
  are now capped at 64 KiB (413 past that), the `X-Forwarded-For` fallback for client-IP
  resolution is removed (a spoofable path around SWAG's trusted `X-Real-IP`), and the on-disk
  OAuth token store is no longer re-decrypted on every single `/mcp` request (now a 2-second TTL
  cache, preserving near-real-time revocation).
- **SEC-07**: `scripts/backup.sh`/`restore.sh` hardened rather than removed -- `umask 077` +
  `chmod 600` on the backup archive, and `restore.sh` now rejects any archive entry with an
  absolute path or `..` traversal before extracting.
- **SEC-08**: `job_squire_cli` flags that get f-string-interpolated into generated config files
  (`--admin-username`/`--admin-password`/`--user-password`, `--hostname`/`--mcp-hostname`/
  `--subdomain`/`--domain`/`--url`, DuckDNS/Cloudflare `--token`) are now validated at the input
  boundary against control-character, hostname-shape, and YAML-unsafe-character injection, closing
  several ways a crafted flag value could smuggle an extra line into `.env`/nginx confs or break
  out of a quoted YAML scalar.
- **SEC-09**: `job-squire update` now runs `cosign verify` against a pulled image immediately after
  the pull, before the running container is ever stopped and replaced -- a failed verification (or
  a missing `cosign`) now fails closed with an operator-facing error instead of silently running an
  unverified image. This is a breaking change for hosts without `cosign` installed (link to install
  instructions included in the error). The Tailscale/Ollama vendor install scripts' own unpinned
  `curl | sh` pattern is documented as an accepted risk instead (no tagged releases exist to pin
  against).
- **SEC-10**: `apply_analysis()`'s automated ("Analyze now") writeback path could write a
  model-returned `{id, analysis}` pair to *any* job id in the database -- since job descriptions
  are untrusted input replayed into every AI prompt, a prompt-injected description could redirect
  fabricated analysis onto a different job with no human review in the loop. Writeback is now
  scoped to the exact set of job ids exported in that call, mirroring the scoping
  `run_triage_batch` already had. Also labels all untrusted job text as data via a notice appended
  in `call_with_fallback()`, the shared choke point nearly every AI call already routes through.
- **SEC-11**: `--admin-password`, `--passphrase` (backup/restore), and `--token` (configure) used
  to accept secrets directly as CLI flags -- visible in `ps` and left in shell history. Added
  `--*-file` / environment-variable alternatives for all three; the interactive hidden-input
  prompt stays the default.
- **SEC-12**: the MCP OAuth bearer check used plain `in` dict-membership instead of a constant-time
  comparison; replaced with `hmac.compare_digest` per candidate. `/oauth/authorize`'s login check
  was a username-enumeration timing oracle (only known usernames triggered a password hash check);
  it now always hashes against a fixed dummy hash on an unknown username so both paths cost the
  same. `/api/ingest` had no rate limit at all; added one (30/min, 300/hour).
- **SEC-13**: documented the redaction pattern set's real scope (US phone/SSN/street-suffix shapes,
  English name stopwords -- a scope gap, not a bypass) in `docs/configuration.md`, and added an
  operator-configurable `redact_extra_patterns` list (Settings → AI → Privacy) merged into the same
  redaction pass.
- **SEC-14**: the resume upload/convert path had no cap beyond the blanket 10 MB upload limit on
  what a `.docx` could decompress into or how many pages a `.pdf` could claim. Added a
  100 MB-uncompressed cap (checked before extraction) and a 500-page cap (checked before
  `extract_text()` runs on any page), closing a zip-bomb/pathological-PDF DoS on this
  `@admin_required` route.
- Alpine base image: bumped `c-ares`/`jq`/`libssl3`/`libcrypto3` and, in this release, `curl`/
  `libcurl` (8.21.0-r0 → 8.22.0-r0, clearing 10 CVEs) ahead of the pinned LinuxServer base's own
  release cadence. Ignored two CVEs (`CVE-2025-47273`, `CVE-2026-59890`) traced to pip's own
  vendored `setuptools`/`msgpack` copies, unreachable at runtime and with no upstream fix yet.

### Added

- CI: SHA-pinned every GitHub Actions reference across all four workflows (was mutable-tag),
  and added five new advisory-only (non-blocking) gates -- `ruff format --check`, `mypy`,
  `bandit`, `gitleaks`, `actionlint`, and `hadolint` against the Dockerfile -- plus a
  cross-platform (macOS/Windows) test job for `job_squire_cli`, which ships as a pip-installed
  host CLI rather than code that runs inside the container.
- `job-squire tailscale`/vendor-installer risk documentation, `docs/configuration.md`'s new
  "Redaction scope" section, and substantially expanded test coverage across the CLI and app
  (coverage floor raised 33% → 50%; a dedicated `tests/test_worker.py` for the APScheduler
  process, which previously had none).
- A route-smoke test that walks the live URL map and hits every GET route once as a logged-in
  admin -- the safety net for the blueprint split below, since a missed `url_for()` rename only
  breaks at render time, not at import time.

### Changed

- Split `app/main.py` (3,851 lines) into five domain blueprints -- `contacts.py`, `ai_tasks.py`
  (plus a new shared `task_status.py` for the background-task/poll machinery both it and the jobs/
  kits blueprints need), `kits.py`, `jobs.py`, and `settings.py` -- leaving `main.py` as the
  528-line core/shared module (health, dashboard, timeline, setup, shared helpers). Every
  `url_for()` call site across templates and Python is updated in the same commits; route paths
  and behavior are unchanged.
- Migrated the MCP SDK from 1.x to 2.x in both the app's MCP server and `job_squire_cli`'s query
  client/group (`FastMCP` → `MCPServer`, `httpx` → `httpx2`, `CallToolResult` fields renamed to
  snake_case). An unexpected exception raised inside a tool body now reaches the MCP client as a
  generic "Error executing tool" message rather than the original exception text -- a deliberate
  hardening confirmed against the SDK source, not a regression.
- `release.yml`'s version-stamp step no longer pushes directly to `main` (branch protection didn't
  actually scope direct pushes to any identity, so this bypassed required checks entirely); it now
  opens a PR and relies on the repo's existing native auto-merge to gate the merge the same way a
  human PR is gated.
- Routine dependency maintenance: `cryptography`, `pypdf`, `gunicorn`, `markdown`, `mcp` (1.x line),
  `uvicorn`, `ruff`, `actions/setup-python`, and `github/codeql-action`, plus Dependabot
  configuration to stop proposing unresolvable lone `pydantic`/`pydantic-core` bumps and a
  major-version hold on `mcp` until the 2.x migration above landed.
- The build's SBOM is no longer committed to the repository; `cosign attest` already signs the
  same SBOM against the exact published image digest, which can't go stale the way a separately
  git-tracked copy could.

### Fixed

- **REL-01**: `job_prep_interview`, `ai_analyze`, and the resume-interview turn now run on the
  existing background-thread + poll pattern instead of the request thread, closing the same class
  of gunicorn-timeout SIGKILL an earlier incident hit on a long-running ATS-gap analysis.
- **REL-02**: `_run_ats_after_kit` now checks `AIConfig.api_enabled` instead of the legacy `mode`
  column.
- **REL-03**: added a DB-level `UniqueConstraint("source", "external_id")` on `Job` -- a scheduled
  search racing a concurrent MCP `add_jobs` call could previously both pass a read-then-insert
  duplicate check before either committed. The migration normalizes and dedupes any pre-existing
  duplicates without deleting data.
- **REL-04**: the Anthropic provider's HTTP timeout is no longer hardcoded to 300s regardless of
  mode -- it now uses the same 55s default every other provider in the fallback chain uses,
  keeping 300s only when extended thinking is on, so a stalled rank-1 provider fails fast into the
  next one instead of blocking for five minutes.
- **REL-06**: every scheduled job gained a `misfire_grace_time` (previously unset, so an overrun
  search could silently drop its next scheduled run with no record) and a logged
  `EVENT_JOB_MISSED` listener.
- **PERF-01**: `Job.interviews` now loads via `lazy="selectin"` instead of the implicit
  `lazy="select"` default, replacing ~201 queries with a handful when building AI exports across
  ~200 jobs.
- **PERF-02**: the dashboard and 12-week timeline chart no longer load entire tables into memory
  just to compute counts/derive chart data already available from an existing aggregate query or a
  365-day window.
- **PERF-03**: added a matching index for `app/search.py`'s per-item ingest dedupe filter, which
  was triggering a full table scan on every ingested job.
- **PERF-04**: the MCP static-key auth path no longer writes `mcp_api_key_last_used_at` and commits
  on every single call; throttled to once per 5 minutes.
- Fixed a Podman rootless "pasta" network mode incompatibility that made `job-squire proxy`
  raise outright against a pre-existing reverse proxy running in that mode, and a second-instance
  MCP port bug where the container-side `MCP_PORT` env var was never written, silently binding
  every instance after the first to the wrong port.
- Fixed `podman-compose` 1.5.0 rejecting the `--project-directory` flag entirely (redundant given
  existing absolute paths and `cwd=root`, so simply dropped), and hardened the post-compose
  health-check wait: budget raised from ~60s to ~120s to actually fit the app image's own
  healthcheck timing, and a runtime-reported "unhealthy" status is now treated as a terminal
  failure instead of silently exhausting its retry budget.
- `job-squire configure NAME --mcp-token ...` and `job-squire create --import-from` were silently
  broken against every instance created since the 2026-07-17 volume migration -- both still tried
  to open a host-path SQLite file that stopped existing once `/data` became a named Docker volume.
  Both now perform their reads/writes via `docker/podman exec` into the instance's own running
  container, the same pattern already used elsewhere in the CLI for this exact problem.
- Consolidated nine separate per-test-file login helper copies into one shared set in
  `tests/conftest.py`, and isolated `tests/test_migrations.py`'s fixture onto a private in-memory
  database -- it previously dropped/recreated the shared suite's real database around every
  migration test, making the rest of the suite's pass/fail order-dependent on migration tests never
  running in between.

### Removed

- Swept confirmed dead code (an unused `_has_any_provider()` helper, unused `AITaskConfig`/
  `AI_TASK_LABELS` fields, a duplicate `time` import in `app/mcp_server.py`, several test-only
  ops-layer functions superseded by other code paths already doing the same job) and stale
  documentation (a nonexistent legacy MCP token route, a wrong MCP tool count, an inaccurate
  `/api/ingest` API reference section, 16 undocumented modules in `docs/code-reference.md`).

## [0.7.27] - 2026-07-19

### Fixed

- `enable_tailscale_serve`'s readiness check (added in 0.7.26) inferred whether a tailnet had HTTPS
  Certificates turned on from whether `CertDomains` appeared in `tailscale status --json` --
  confirmed against a real account today that this misses the case where HTTPS Certificates was
  never enabled at all: `CertDomains` was simply absent from the JSON rather than an empty list,
  which the check read as "unknown, proceed" instead of catching it, letting `enable` spend its
  full `enable_serve_port` timeout only to fail with a bare, unexplained subprocess timeout.
  `enable_tailscale_serve` now calls a new `provision_cert()` (a direct `tailscale cert <hostname>`
  probe, on its own generous 90s timeout) before ever touching `serve`, surfacing Tailscale's own
  real error text -- including the exact "your Tailscale account does not support getting TLS
  certs" case -- with the fix spelled out (enable HTTPS Certificates at
  https://login.tailscale.com/admin/dns) instead of an inferred guess. This also pre-warms the
  certificate, since Tailscale provisions it lazily on first request and that can be slow; the
  later `enable_serve_port` call now finds it already cached rather than racing a cold first
  request inside its own tighter window.

## [0.7.26] - 2026-07-19

### Added

- `job-squire tailscale status` no longer requires an instance NAME -- run bare, it now prints a
  direct read of the host's Tailscale client itself (installed, daemon reachable, backend state,
  DNS name, MagicDNS, HTTPS Certificates, operator permission) via a new `check_client_health()`,
  rather than only ever reporting one instance's Serve on/off flag. With a NAME, it also now shows
  an in-progress `enable` clearly (stage reached, last error, and whether to re-run `enable` to
  continue or `disable` to undo), instead of collapsing to a plain "not enabled."
- `enable_tailscale_serve` now polls the client's backend state up to three times (every attempt
  must read `Running`, not just the last) before ever calling `tailscale serve`, and fails fast
  with an actionable message -- pointing at the macOS system-extension approval in System
  Settings, or the tailnet admin console for HTTPS Certificates -- instead of a bare 30-second
  timeout with no diagnostic signal. `job-squire tailscale enable NAME` also now prints a resume
  notice (with the last recorded error) when it picks up an incomplete setup instead of silently
  redoing everything from scratch.

### Fixed

- `job-squire tailscale disable NAME` used to refuse to do anything ("does not have Tailscale
  Serve enabled") if a previous `enable` had failed partway through, even when Serve ports had
  already been turned on for that instance -- there was no way to unwind a partial setup short of
  running raw `tailscale serve --https=<port> off` by hand. `TailscaleState` now tracks which step
  `enable` reached (`ports_on` / `env_set` / `recreated` / `done`), and `disable` unwinds from any
  of those, not only a fully completed enable. `remove`/`uninstall`'s Tailscale cleanup offers
  were updated to match, so a partially-enabled instance is still offered for cleanup rather than
  silently skipped.

## [0.7.25] - 2026-07-19

### Changed

- The Getting Started walkthrough's "Email notifications" step (added in 0.7.24) now sits right
  after AI setup instead of at the end, before profile/search/job boards -- grouping the two "how
  much does this instance talk to the outside world" decisions together so the rest of the
  walkthrough runs uninterrupted once they're settled. `save_ai`'s "continue" now lands on
  notifications instead of profile, and notifications' own "continue"/"no email" now lands on
  profile instead of the checklist overview.

## [0.7.24] - 2026-07-19

### Added

- The Getting Started walkthrough now ends with an "Email notifications" step: a low-friction path
  to configure the search digests, follow-up reminders, and weekly review emails that used to
  require finding Settings → Email unassisted. It recommends SMTP2GO (free forever, no credit
  card, single-sender email verification with no DNS records needed, and the best deliverability
  of any free tier we evaluated) as the primary path, with a Gmail app-password fallback for
  anyone who'd rather not sign up elsewhere. Both link straight to the provider's setup page; the
  actual host/port/username/password fields are the same ones already in Settings → Email, saved
  through the same `settings_smtp` route (no new storage, no new integration). A "Continue without
  email notifications" option marks the step done without configuring anything, mirroring the AI
  step's "Continue without AI" -- an explicit opt-out that stops the checklist nagging, distinct
  from the generic "Skip for now" that leaves it flagged as still needing attention.

### Fixed

- `POST /settings/smtp` and `POST /settings/test-email` now honor a relative `next` form field via
  the same `_safe_next()` guard `/settings/search` already uses, instead of always bouncing back
  to the standalone Settings page -- what let the new Getting Started step reuse both routes
  directly and land back on itself, rather than needing its own copies of the save/test logic.
- Settings → Email's copy no longer recommends SendGrid, which ended its free tier in July 2025;
  it now leads with SMTP2GO and links to the new Getting Started walkthrough for anyone who wants
  a guided setup.

## [0.7.23] - 2026-07-19

### Added

- `job-squire tailscale disable` now offers to remove the Tailscale client itself once it turns
  Serve off, mirroring `remove`'s existing offer: only if no other registered instance still has
  Serve enabled and job-squire is the one that installed the client (`tailscale enable`'s
  `ensure_tailscale_ready`, never a client the operator already had running). New
  `--skip-client-cleanup` opts out of the offer entirely; `--yes` skips the prompt. The shared
  "offer to remove the client" logic used by both `remove` and `tailscale disable` now lives in
  one helper (`_offer_tailscale_client_removal_if_unused`) instead of two copies.

### Fixed

- `tailscale enable` now checks the target instance's mode before installing or logging into
  Tailscale, failing immediately for a network-mode instance instead of only after walking the
  operator through a full client install and `tailscale up` login -- Tailscale Serve is a
  local-mode-only private front door and was never going to apply once that setup finished.
- A fresh Tailscale client install (via `tailscale enable`) now automatically runs `sudo tailscale
  set --operator=$USER`, so the newly-installed client doesn't require `sudo` for every subsequent
  `tailscale` command. Previously the operator had to notice and run this by hand after `tailscale
  up` failed with "Access denied: prefs write access denied."

## [0.7.22] - 2026-07-19

### Added

- `job-squire create --mode network` now offers to provision a reverse proxy automatically right
  after the instance comes up, instead of requiring a separate, easy-to-miss `job-squire proxy
  NAME` afterward -- detects an existing SWAG/nginx proxy and asks to configure it, or offers to
  install a fresh SWAG container if none is found. `--skip-proxy-setup` opts out; `--yes` (already
  used for the runtime/Ollama prompts) skips the prompt too. The standalone `job-squire proxy`
  command is unchanged and still the way to (re-)configure it later.
- `job-squire remove` now offers the reverse of the above for a network-mode instance: delete its
  confs from whatever proxy is running and reload it, then -- only if that proxy is the CLI's own
  installed SWAG and no other instance still uses it -- offers to remove SWAG entirely, including
  its DNS/TLS configuration (DuckDNS/Cloudflare credentials, the Let's Encrypt certificate), which
  isn't per-instance and has nowhere else to be cleaned up automatically. A third-party proxy the
  operator already had running is never touched beyond its own confs. `--skip-proxy-cleanup` opts
  out of both offers. The "no other instance still needs it" check now cross-references the
  registry as well as the confs directory, so a registered network-mode instance missing its confs
  for some other reason doesn't get its shared SWAG pulled out from under it.
- `job-squire uninstall` now gets the same reverse-proxy/SWAG cleanup offer as `remove` above,
  applied once to the whole batch of network-mode instances being uninstalled rather than per
  instance. Also gated by `--skip-proxy-cleanup`.
- `job-squire remove`/`uninstall` now also offer to turn off Tailscale Serve for a local-mode
  instance that had it enabled -- otherwise `tailscale serve` keeps forwarding that tailnet HTTPS
  port to a container that no longer exists. State is read before teardown so `--delete-data`
  doesn't remove the manifest out from under the check. `--skip-tailscale-cleanup` opts out;
  `uninstall` asks once for the whole batch, same shape as its proxy/DNS offer.
- `job-squire tailscale enable` now installs and logs in the Tailscale client itself, with consent,
  instead of assuming it's already there: if the binary isn't on PATH, it offers a per-OS install
  (Homebrew cask on macOS, the official install script on Linux, `winget` on Windows) via the same
  `InstallPlan` machinery `ops/runtime.py` uses for the container runtime; if it's installed but this
  device isn't logged into a tailnet yet, it offers to run `tailscale up`. Whether job-squire
  installed the client or found it already there is recorded to a machine-wide
  `tailscale_install.json`, mirroring how `ops/runtime.py` tracks the container runtime. `remove`/
  `uninstall`'s Tailscale offers now extend to the client itself, gated on that record: `remove`
  offers full removal only when this was the last instance with Serve enabled *and* job-squire
  installed the client (same "last instance + installed by the CLI" shape as the SWAG offer);
  `uninstall` offers it unconditionally, once, since every instance is already gone by the time it
  runs. Both stay under `--skip-tailscale-cleanup`.

### Changed

- Removed internal AI-build-process documentation and code comments: the `docs/PROMPTS-*.md` build
  scripts, a `docs/PLAN-*.md` session-starter script, and the `docs/PLAN-*.md` design docs whose
  work has since fully shipped (multi-provider AI, the single-container/CLI deployment overhaul, AI
  privacy redaction) are removed, and every `(Prompt Cx)` / `(PLAN-deployment-modes.md Section N)`
  citation pointing at them across the app, the CLI package, tests, and deployment scripts is
  rewritten to explain itself inline instead. `docs/PLAN-onboarding.md` and
  `docs/PLAN-ollama-assist.md` are kept, since both still track real unfinished work. No behavior
  change.

## [0.7.21] - 2026-07-18

### Fixed

- `bootstrap.sh`'s venv-reuse check only looked for `bin/python`, not `bin/pip`. `python3 -m venv`
  creates the interpreter symlink before it bootstraps pip via ensurepip, so a run that failed
  partway through that step (e.g. ensurepip missing, as in 0.7.20's fix) left a venv with a working
  python but no pip -- a later run would see `bin/python`, skip both the ensurepip check and
  recreation, and fail on the `bin/pip install` line with "not found". The check now also requires
  `bin/pip`, and wipes the venv directory before recreating, so a botched prior attempt self-heals
  on the next run instead of getting stuck.

## [0.7.20] - 2026-07-18

### Added

- `bootstrap.sh` now detects a missing `ensurepip`/`venv` module before creating the CLI's virtual
  environment (the "ensurepip is not available" failure some distros hit on `python3 -m venv`).
  It reads `/etc/os-release` to identify the distro family (Debian/Ubuntu, Fedora/RHEL/CentOS/
  Rocky/Alma, openSUSE/SLES, Alpine, Arch), maps that to the matching package manager and package
  name (version-pinned `python3.X-venv` on Debian/Ubuntu, plain `python3-venv` elsewhere), and
  prompts before installing it with `sudo` if needed. Falls back to probing for any known package
  manager if the distro can't be identified, and to a clear manual-install message if nothing
  matches (or on Arch, where this is bundled by default and not a package issue).

## [0.7.19] - 2026-07-18

### Added

- Auto-triage (Feature 1) now also runs on its own standalone interval (`TRIAGE_INTERVAL_MINUTES`,
  default 5, `0` disables), independent of the search cadence. Previously it only fired inside the
  post-search-run hook, so jobs added between runs (e.g. via the MCP `add_jobs` tool) sat unscored
  until the next scheduled search. A `threading.Lock` guards against the interval job and the
  post-search trigger scoring the same job concurrently.

## [0.7.18] - 2026-07-18

### Fixed

- Closed 14 CodeQL open-redirect findings (`py/url-redirection`) by rewriting the shared
  `_safe_next()` helper in `app/main.py` to parse the `next` form field with `urlsplit()` instead
  of a raw `startswith()` check. The old check only rejected values starting with `//`, missing a
  known bypass where some browsers normalize a leading `/\` to `//` and treat the result as a
  protocol-relative redirect. All 14 call sites route through this one helper.
- Hardened the AI Provider `base_url` field (`app/main.py`, `ai_provider_add`/`ai_provider_edit`)
  against a CodeQL SSRF finding (`py/full-ssrf`) by restricting it to `http`/`https` URLs with a
  host. Private/loopback/LAN addresses are still allowed on purpose — this field exists so an
  admin can point at a self-hosted OpenAI-compatible endpoint (Ollama, LiteLLM, an internal
  server), often on localhost or the LAN.

## [0.7.17] - 2026-07-18

### Added

- Application kits are now ATS-cleaned on save. The Unicode punctuation that Applicant Tracking
  System scanners choke on (em/en dashes, curly quotes, fancy bullets, exotic and zero-width
  spaces, and the (TM)/(R)/(c) symbols) is replaced with plain ASCII equivalents. The cleaning is
  idempotent and leaves accented letters untouched. It runs on every save path: the MCP
  `save_kit` tool and both API build routes (`run_build_kit_api`, `build_kit_api_adhoc`).
- Saving a kit now auto-exports the Tailored Resume and Cover Letter sections as separate PDF
  attachments on the job, alongside the existing `.docx` kit. The new `app/kit_export.py` splits
  the kit across all three heading styles Claude uses (Markdown, bold, and numbered all-caps),
  flattens each section to plain text, and renders it with a dependency-free base-14 Courier PDF
  writer (no reportlab or weasyprint). Re-saving a kit refreshes these PDFs in place and never
  touches user-uploaded files. Ported from the job-tracker project (co-authored by Caleb Andrews).

### Changed

- The Notes block on the job detail page is now collapsible (collapsed by default, no JavaScript).

## [0.7.16] - 2026-07-18

### Fixed

- Triage Batch reported jobs as scored but the fit scores never appeared on the dashboard or on
  individual job entries. The scores were applied in memory and then silently discarded before
  they reached the database, so the batch summary showed `scored=N` while the DB still held no
  scores at all. The cause was an ordering problem specific to the manual batch: `run_triage_batch`
  applied each score to a job object and then made the next AI call before committing, but the
  ranked-chain provider path (`call_with_fallback`) begins with `db.session.remove()`, which throws
  away the session and every uncommitted change in it and detaches the job objects. Each retry
  call therefore wiped the scores applied just before it, and the final commit persisted nothing.
  This only surfaced with a local Ollama/LiteLLM provider, because a slow model routes every job
  through the interleaved sub-batch and one-by-one retry ladder, whereas a fast hosted provider
  answered the whole batch in a single call and committed before any second call could clear it.
  `run_triage_batch` now collects all scores across every retry pass and writes them in a single
  re-fetch-and-commit after all AI calls are done, mirroring the ordering `run_auto_triage` already
  uses. It also only accepts result IDs that were actually part of the batch, so a model that
  hallucinates or renumbers IDs can no longer score unrelated rows. A regression test drives the
  batch through a provider that calls `db.session.remove()` on every call and asserts the scores
  are readable back from the database.

## [0.7.15] - 2026-07-18

### Fixed

- Triage Batch failed against a local Ollama/LiteLLM provider on any batch larger than a single
  job. The manual tool builds one prompt for the whole batch and called the provider with a fixed
  55-second read timeout, which is fine for a hosted API but far too short for a local model, which
  generates the entire multi-job response on the user's own hardware and routinely needs minutes.
  A healthy run was aborted mid-generation with `Read timed out. (read timeout=55)`; a single-job
  run worked only because it finished in time. `call_openai_compat` now derives its read timeout
  from the provider: local providers (Ollama, LiteLLM) get a much longer window (default 300s,
  overridable via `AI_LOCAL_HTTP_TIMEOUT`), while hosted providers keep the short value
  (overridable via `AI_HTTP_TIMEOUT`). In addition, `run_triage_batch` no longer treats an initial
  full-batch failure as terminal: it now falls through to the existing sub-batch-of-5 then
  one-by-one retry ladder, feeding the provider smaller prompts it can complete in time, so only
  jobs that fail every pass are reported as failed. Tests added for both the timeout wiring and the
  recovery and persistent-failure paths.
- Getting Started's "Run first search now" button silently did nothing when the "Automated search
  (3x/day on weekdays)" toggle was left off. The button appears whenever search targets, a location,
  and at least one job board are set, independent of that toggle, but `_run_search_locked()` returned
  early on `not SearchConfig.enabled` before creating a `SearchRun` row. The background thread
  therefore no-op'd, no "running" row ever appeared, and the Getting Started page polled in the
  "unconfirmed" state until it gave up: no stopwatch, no update, no finish. The `enabled` flag governs
  the automated scheduler only, so the gate is now scoped to `trigger == "scheduled"`; a manual run
  (the button and Settings -> Run) always executes. Regression tests added for both paths.

## [0.7.14] - 2026-07-18

### Fixed

- Getting Started's "First Search" step still looked stuck at 0.7.13, even after the 0.7.12 fix
  for the crash/no-op cases. Root cause this time wasn't a crash -- it's that a real run can
  legitimately take a long time: `providers.py` throttles 60-120s *between every title* on a given
  provider, and providers run one at a time, so a handful of titles across a couple of boards can
  genuinely take tens of minutes. `SearchRun.found`/`detail` were only ever written once, at the
  very end of the run, so a run working correctly but slowly looked identical from the outside to
  one that was actually stuck: a static "still running" message with zero information the whole
  time. It also interacted badly with 0.7.12's own fix: capping the "confirmed running" auto-reload
  at ~5 minutes (as a belt-and-suspenders safety net) meant the page stopped auto-refreshing on any
  run that legitimately took longer than that, even though it was still working.
  `_run_search_locked()` now commits a live one-line progress update (current job board, running
  total found) after every provider via a new `_mark_progress()` helper, so a mid-run poll shows
  real, moving state -- this also shows up for free in Settings' "Recent search runs" table, which
  already renders `detail` inline. The Getting Started page now also shows a client-side elapsed
  timer ("Running for Xm Ys") ticking every second from `SearchRun.started_at`, independent of the
  reload cycle, and the confirmed-running auto-reload no longer gives up on a timer -- it backs off
  from every 5s to every 15s (after 2 minutes) to every 30s (after 10 minutes) instead, since a
  confirmed row is now guaranteed to eventually resolve to ok/error regardless of how long it takes.

## [0.7.13] - 2026-07-18

### Added

- `job-squire create` now checks this host's local-AI (Ollama) capability once a freshly created
  instance's container is confirmed running (same detection behind `job-squire ollama
  check`/`setup`). If the machine can't reasonably run local models, `create` says nothing;
  otherwise it offers to install Ollama (if missing) or configure it for the new instance (if
  already installed), stating the model download size before asking. `--yes` (already used to
  skip the container-runtime install prompt) also skips this prompt; a new `--skip-ollama-check`
  flag opts out entirely. Any detection/install/configure failure here is reported but never
  fails `create` itself, since Ollama remains optional.

### Fixed

- `job-squire create` could reuse a leftover Docker volume from a previous instance of the same
  name and silently boot against its old database instead of a fresh one. Root cause: `/data` is
  a named Docker volume, not a host bind mount, and `job-squire remove`'s `compose down` was never
  passed `-v`, so an instance's database (including its admin user/password) outlived removal
  whenever the operator chose to keep the data -- and even when data was deleted, only the host
  data directory went away, never the volume itself. A same-named `create` afterward would
  reattach to that old volume: the freshly generated `ADMIN_PASSWORD` written to the new
  `data/.env` was never actually applied, since `_seed_users` only seeds a user that doesn't
  already exist, so the instance's real admin password stayed whatever the old database already
  had. `create_instance` now checks for a matching leftover volume before writing anything to
  disk and asks to remove it and continue (or aborts if declined); `remove`/`uninstall` now pass
  `-v` to `compose down` exactly when the operator chooses to delete an instance's data, plus a
  `volume ls`/`rm` sweep as a fallback for cases `down -v` can't reach (e.g. the instance's host
  directory is already gone), and report back which volume(s) were actually removed.
- Every CLI-generated `docker-compose.yml`, and the repo's own dev-checkout `docker-compose.yml`,
  now pin their named volume to an explicit `name:` instead of letting Compose apply its default
  project-prefixed naming. Without it, since a CLI-created instance's `container_name` is used
  both as the compose project (`-p`) and as the volume key's own prefix, the volume Docker/Podman
  actually created came out doubled (e.g. `job-squire-testdb_job-squire-testdb-data` instead of
  `job-squire-testdb-data`).

## [0.7.12] - 2026-07-17

### Fixed

- Getting Started's "First Search" step could get stuck claiming a search was running forever,
  with no results and no error shown. Two compounding causes: (1) `run_search()` created its
  `SearchRun` row up front but only finalized `status` at the very end of the function with no
  try/except in between, so any downstream exception (most plausibly `ingest_jobs()`'s `commit()`
  exhausting its SQLite retry budget under the 3-container shared `/data` volume) propagated
  straight out of the daemon thread that runs searches and was silently swallowed, leaving the row
  stuck at `status="running"` forever; and (2) the Getting Started page had no way to tell "no run
  ever started" from "still running" -- it kept `?started=1` on the URL across every auto-reload,
  so if `run_search()` ever took one of its silent no-op paths (search disabled, no titles, or
  another run already holding the lock) and never created a row at all, the page polled forever
  regardless. `_run_search_locked()` now always finalizes the row to `status="error"` on failure,
  and the Getting Started polling now distinguishes a confirmed running row from an unconfirmed
  one and gives up after a bounded number of reloads instead of trusting `started=1` indefinitely.
- `job-squire ollama setup` wrote the bare Ollama host (e.g. `http://host.docker.internal:11434`,
  no `/v1`) straight into `ai_provider_configs.base_url`. `app/ai.py`'s `call_openai_compat()`
  always appends `/chat/completions`, and Ollama only serves that route under `/v1`, so every real
  triage/analysis call 404'd -- masked from the CLI's own round-trip test, which deliberately hits
  a different, always-present Ollama route. Added an idempotent `_openai_compat_base_url()`
  normalizer at both the DB-write choke point (`app/ollama_provider_cli.py`) and the CLI's
  dry-run/success-message path.
- Uploading a docx/pdf directly as `kind="Resume"` (the paste-back markdown slot shown on the
  Getting Started profile page) stored raw binary and crashed with `UnicodeDecodeError`, because
  the singleton upsert in `save_resume_draft()` didn't route through the same docx/pdf
  auto-convert path "Base Resume" uploads already used. `kind="Resume"` can now hold multiple
  variants with an `is_base` flag marking which one is used for tailoring, and direct uploads to
  this slot are now converted to markdown or rejected outright -- no raw-binary fallback, which is
  what makes the original crash structurally impossible now.
- `ci.yml`'s "Commit SBOM if changed" step and `release.yml`'s new "Stamp CLI version and commit"
  step (0.7.11) can both push to `main` off the same triggering push whenever it touches
  `VERSION` -- observed immediately when 0.7.11 shipped: `release.yml` landed its stamp commit
  first, and `ci.yml`'s SBOM push then failed with a plain non-fast-forward rejection. Both steps
  now retry with a `fetch` + `rebase` on push failure instead of failing the whole workflow over a
  same-second collision.

## [0.7.11] - 2026-07-17

### Fixed

- `job-squire ollama setup` still opened `<instance_root>/data/job-squire.db` directly from the
  host to write the `ai_provider_configs` row -- a path that stopped existing once `/data` became
  a named Docker volume (0.7.10). The write now execs into the instance's own running container
  (new `app/ollama_provider_cli.py`, invoked the same way `app/backup_cli.py` already is) instead
  of assuming host filesystem access, matching backup/restore's existing approach. Requires the
  instance's container to be running; the error message now says so explicitly instead of the
  stale "bring the instance up" wording.
- `job-squire-cli`'s own `--version` reported a stale `0.7.0+dev` placeholder on every fresh
  `bootstrap.sh` install regardless of which release actually got installed --
  `scripts/stamp_cli_version.py` was only ever wired into `.github/workflows/cli.yml`'s lint/test
  run, which never commits its result. `.github/workflows/release.yml` now runs the stamp and
  commits it as part of cutting each release, retargeting that release's tag at the resulting
  commit.

## [0.7.10] - 2026-07-17

### Fixed

- Sporadic `sqlite3.OperationalError: disk I/O error` / `database is locked` under concurrent
  access has been traced to the bind-mount bridge layer on macOS (OrbStack/Docker Desktop's
  virtiofs/gRPC-FUSE) rather than real disk, permissions, or corruption problems -- WAL-mode
  SQLite over that bridge intermittently loses consistency under concurrent access. `/data` is
  now a named Docker volume (native daemon-managed storage, not bridged through the host
  filesystem) instead of a host bind mount. Only `data/.env` remains a bind-mounted host file,
  since compose's `env_file:` directive has to read it before the container or its volume even
  exist.
- `db.session.commit()` call sites across the app could still surface that same transient error
  unhandled, including a worse compounding case where reading an ORM attribute right after commit
  (SQLAlchemy's default `expire_on_commit` forces a fresh SELECT on next read) crashed a second
  time inside an exception handler. All commits now route through a new retrying `commit()`
  helper (`app/db_utils.py`), `expire_on_commit` is disabled app-wide, and a new regression test
  (`tests/test_no_raw_commits.py`) fails the suite if a raw `db.session.commit()` call reappears
  outside that helper.
- CI/CLI lint failures from unused imports left behind by the adopt-command removal below.

### Removed

- `job-squire-cli`'s `adopt` command and all three-container-to-single-container migration
  tooling (`AdoptResult`, `adopt_instance()`, `NotALegacyInstallError`, `legacy_cookie_name()`,
  `docs/adopt-single-container.md`, `scripts/adopt-single-container.sh`) -- no installs remain on
  the old three-container topology, so there was nothing left to migrate. `docker-compose.single.yml`
  is renamed to `docker-compose.yml`, now the only compose file.

### Changed

- Since `job-squire-cli` can no longer reach a named volume's contents by walking a host path,
  backup/restore now goes through the running container: new `app/backup_cli.py` (invoked as
  `python -m app.backup_cli`) streams a WAL-safe snapshot via `docker`/`podman exec`, and
  `restore_instance` creates the container unstarted, `docker cp`s the restored data into the
  fresh volume, then starts it. `scripts/backup.sh`/`restore.sh` reworked to match.

## [0.7.9] - 2026-07-17

### Fixed

- `app/ai.py`'s `run_triage_batch()` (the manual `/tools/triage-batch` tool) had several raw,
  unwrapped SQLAlchemy calls -- the initial unscored-jobs fetch, four early-return `.count()`
  calls, the final commit, and the final remaining-count -- that could still raise a raw
  `sqlite3.OperationalError: disk I/O error` 500 from the same transient bind-mount hiccup that
  `d9a9c23` (this file, `with_db_retry()`) fixed for `onboarding.get_state()` and `search.py`, but
  never got wired into this function. All six call sites now route through `with_db_retry()`.
- `job-squire ollama setup`'s `--base-url` defaulted to `http://localhost:11434`, which can never
  work: the app runs inside the single container, and "localhost" there always means the container
  itself, never the host Ollama is actually running on. The default is now
  `http://host.docker.internal:11434` (`ops/ollama_assist.py`'s new `OLLAMA_CONTAINER_HOST`), and
  `ops/compose.py`'s generated compose file (plus the repo's own `docker-compose.single.yml`) now
  declare `extra_hosts: ["host.docker.internal:host-gateway"]` unconditionally so that name
  resolves on Linux too, not just Docker Desktop/OrbStack's macOS/Windows built-in DNS. The
  post-setup round-trip test (which runs from the CLI/host process, not the container) now probes
  `localhost` instead of the container-facing default, since `host.docker.internal` doesn't resolve
  from bare host. An operator-supplied `--base-url` (Ollama on another machine) is unaffected.
- Getting Started → "Resume & documents" step never marked complete for a user who uploaded
  their own resume file: the step's completion check only recognized a `kind="Resume"`
  `CandidateAsset`, which was reserved for the AI-generated draft produced by the resume
  interview. A resume uploaded through the normal document form (correctly filed as
  `kind="Base Resume"`) was invisible to that check, so uploading a resume plus adding an
  online-profile link never satisfied the step.

### Added

- `job-squire ollama setup` now also turns on the app's "Automatic Features" toggle
  (`ai_config.api_enabled`) by default once the provider row is written -- previously, writing an
  `ai_provider_configs` row alone left auto-triage/follow-up drafts/weekly review sitting idle
  until the operator separately found and checked that box in Settings. New
  `--skip-enable-features` flag opts out (configure Ollama for manual/MCP-only use without
  touching the toggle). `ops/ollama_assist.py`'s `write_provider_config()` does this defensively
  (a missing/unseeded `ai_config` row warns rather than crashes, consistent with this module's
  existing "additive, never assumed" handling of schema gaps).

- `app/resume_convert.py`: deterministic, non-AI conversion of an uploaded resume document to
  markdown -- docx (via `python-docx`, mapping headings/bold/italic/lists/simple tables), pdf
  (via new dependency `pypdf`, plain text only), and txt/md (passthrough). Uploading a document
  as `kind="Base Resume"` (`app/main.py:settings_asset_upload`) now automatically converts it and
  saves the result as the same `kind="Resume"` markdown draft the resume interview produces
  (`app/onboarding.py:save_resume_draft`), so a plain upload satisfies the Getting Started
  profile step the same way the interview does, with no AI provider required. The converted
  markdown is read back into the "paste your finished resume" box on the Getting Started profile
  step for review/editing. Conversion failures (unsupported file type, corrupted/password-protected
  file, no extractable text) fall back gracefully with a flash message -- the original upload
  always succeeds regardless.

## [0.7.8] - 2026-07-17

### Added

- `job-squire ollama check` / `job-squire ollama setup` (job_squire_cli/ops/ollama_assist.py):
  CLI-side implementation of `docs/PLAN-ollama-assist.md`. `check` detects this *host's* real
  RAM/CPU/GPU (authoritative, unlike an in-container detector, which only ever sees the Docker
  Desktop/Podman VM's allocation) and reports a capability tier with recommended triage/analysis
  models; `setup` installs Ollama via the official channel for the OS if needed, pulls the
  recommended models, bakes the tier's recommended context window into a derived model via a
  generated Modelfile (`ollama create <tag>-ctx<n>` — Ollama's OpenAI-compatible endpoint has no
  per-request way to set context size, confirmed against docs.ollama.com), writes the
  `ai_provider_configs` row for an instance, and runs an end-to-end round-trip test — every step
  reviewable first with `--dry-run`. Model tags (Qwen3.6, Gemma 4, Qwen3, Gemma 3) verified against
  the Ollama library 2026-07-16.
- `AIProviderConfig.num_ctx` (additive migration) and a context-capacity check in
  `call_with_fallback` (app/ai.py): a provider configured with a known context window that's too
  small for a given prompt is now skipped in favor of the next provider in the ranked chain, instead
  of silently sending a request Ollama would truncate without error and returning a plausible-looking
  but degraded answer. If every eligible provider gets skipped this way the resulting error names the
  reason explicitly — meant to surface cleanly through the existing per-batch/per-job error handling
  in unattended worker runs (auto-triage, weekly review, etc.), not just interactive use.
- Settings → AI providers: `triage_model` and `num_ctx` are now editable on the add/edit provider
  forms.
- Prompt chunking for context-constrained providers (app/ai.py): rather than just skipping an
  under-sized provider, tasks that hit `ContextCapacityError` (new — a `RuntimeError` subclass so
  existing callers are unaffected) now shrink the prompt to fit instead of giving up outright. The
  full single-shot prompt is always tried first; chunking is a fallback, never the default, so
  analysis quality is unaffected whenever the configured provider has room. Two strategies, matched
  to the shape of each task: `run_auto_triage`/`run_followup_drafts` batch independent jobs, so a
  capacity failure just means retrying with a smaller batch (`_call_batched_with_capacity_shrink`,
  recursive halving down to one job per call — no reassembly needed, each job is already scored/
  drafted independently). `run_weekly_review`/`run_rejection_analysis` build one aggregate prompt
  over the whole pipeline, so a capacity failure triggers real map-reduce
  (`_run_chunked_or_single` + `_reduce_partial_analyses`): the job list is split into chunks, each
  chunk gets its own analysis pass, then one final call synthesizes the partial results into a
  single coherent review. Whenever the map-reduce path runs, the returned `overall_summary` is
  prefixed with an explicit note that the analysis was chunked due to the model's context window —
  visible in the UI, not just the worker logs — since cross-job pattern detection can be less
  precise across chunk boundaries than a single-pass review.

### Fixed

- `call_with_fallback` (app/ai.py) was reading `AIProviderConfig.model` for every task regardless of
  `is_triage`, so a provider's `triage_model` — settable via `job-squire ollama setup` since it was
  added, but with no Settings form field until this change — was silently ignored in favor of the
  (larger, slower) analysis model on every triage/follow-up call.
- CI's Trivy image-scan gate ("fixable CRITICAL/HIGH CVEs") was failing on curl/libcurl 8.19.0-r0 in
  the LinuxServer Alpine 3.23 base — two HIGH CVEs (CVE-2026-5773, CVE-2026-6276) with no fix
  backported to that branch. Bumped the base image to the Alpine 3.24 line
  (`ghcr.io/linuxserver/baseimage-alpine:3.24-03b33b49-ls6`), which ships curl 8.21.0-r0 and resolves
  both. This also moves the base's Python from 3.12 to 3.14; the full `requirements.txt` lockfile (61
  packages, `cryptography`/`lxml`/`pydantic_core` included) was re-verified to install as binary
  musllinux wheels and import cleanly at runtime under 3.14 before the bump, so the wheel-coverage
  risk retired for 3.12 stays retired. Retires the `.trivyignore` stopgap added while the base was
  still pinned to 3.23.

## [0.7.7] - 2026-07-13

### Fixed

- The AI resume interview (`/getting-started/profile/interview`) could crash
  with a bare 500 and no error message against a slow AI provider. gunicorn's
  worker-timeout watchdog was killing the worker mid-request before the
  provider call's own timeout or fallback logic got a chance to run —
  `requests`' read timeout resets on every socket read rather than covering
  total elapsed time, so a provider trickling a response slowly could run
  past gunicorn's `--timeout` without ever raising a catchable
  `requests.Timeout`. Bumped gunicorn `--timeout` 60→180s as a stopgap;
  moving the interview turn to the same background-thread + poll pattern
  used by every other slow-AI-call route (and possibly a real streaming
  chat session) is tracked as a follow-up in `docs/PLAN-onboarding.md`.
- Getting Started → "Run search now" (and the equivalent button in Settings
  → Search) silently failed every time: the background search thread
  referenced `current_app` after execution had already left the request
  context, raising `RuntimeError: Working outside of application context`
  on every click. Fixed by capturing the real app object before starting
  the thread, matching the pattern already used by every other
  background-thread route in `main.py`.

### Removed

- Dice as a job source (`app/providers.py`). Dice's public RSS feed
  (`dice.com/jobs/rss`) no longer returns RSS — it now serves the same HTML
  search page as a normal browser visit regardless of query params, so the
  adapter's XML parser was silently failing and returning zero results on
  every run with no visible error. Dice's official Jobs API was shut down
  around 2017, and there is currently no free/public replacement, so the
  provider is removed rather than patched. `PROVIDERS`, the `search_dice`
  adapter, RSS-parsing helpers used only by it, and all related UI copy,
  docs, and tests were removed.

### Changed

- Job source ordering (`PROVIDERS` registry, and everywhere it drives
  display order — Settings → Sources, Getting Started → Providers): The
  Muse and Jobicy, the two remaining sources that need no API key, now
  list first.
- New installs now start with The Muse enabled by default, so the first
  automated search isn't empty before any credentials are configured.
  Jobicy is not used for this since it's remote-only and would silently
  skip on-site/hybrid searches. Existing installs are unaffected — this
  only seeds a row when none exists yet for that provider.
- USAJOBS's description no longer references "the Vegas area" — Job Squire
  is a general-audience self-hosted tool, not scoped to one metro.
- UI/validation text that showed a hardcoded example location ("Henderson,
  NV" placeholder on Getting Started, "Boise, ID" in the search-settings
  validation message) now picks a random city from a top-50-US-cities list
  (`app/sample_locations.py`) on each render instead.

## [0.7.6] - 2026-07-12

### Added

- Getting Started → Resume: Phase 2 of the onboarding walkthrough
  (`docs/PLAN-onboarding.md`). Candidates with no resume yet can now build
  one through an interview, in whichever of the three AI modes they're
  already using:
  - **Interactive** — a one-question-at-a-time chat right in the wizard
    (`/getting-started/profile/interview`), driven through the configured
    AI provider chain.
  - **Claude connector** — a new on-demand routine that has Claude
    interview conversationally and save the result directly via a new
    `save_resume_draft` MCP tool.
  - **Any free AI chat** — a self-contained copy-paste prompt; paste the
    finished resume back into the wizard.
  - All three write through one function (`onboarding.save_resume_draft`)
    to a new `CandidateAsset` kind, `"Resume"` (AI-generated), kept
    separate from an uploaded `"Base Resume"` so re-running the interview
    replaces its own draft without touching anything uploaded. Extracted
    background facts are folded into `candidate_profile.md`.
  - Interview content follows current (2026) resume practice: ATS-friendly
    single-column reverse-chronological format, one page under 5 years of
    experience / two pages at 5+, quantified accomplishments, a
    keyword-matched skills section, and no age/marital/health signals.

## [0.7.5] - 2026-07-12

### Fixed

- Settings tabs (`app/static/app.js`) ignored the URL hash entirely and
  always restored whichever tab was last saved in `localStorage` — so a
  link or bookmark to e.g. `#tab-claude` landed on whatever tab you'd
  last had open, not the AI tab the fragment names. The hash now takes
  priority on load, is kept in sync as you switch tabs, and is followed
  on `hashchange` (back/forward).
- Several settings cards, including AI → Providers, referenced theme
  variables (`--surface`, `--surface-alt`, `--border`, `--text-muted`,
  `--danger`, `--success`, etc.) that were never defined in `style.css`,
  so their hardcoded `var(..., #fallback)` colors always won regardless
  of light/dark mode. Defined all of them as aliases onto the existing
  `--panel`/`--line`/`--muted`/`--red`/`--green` tokens for both themes.
- The Muse's API key field showed "(optional)" twice — once baked into
  the field label in `app/providers.py`, once added again generically by
  the template based on `required: False`.
- Getting Started → "Job boards": each keyless-provider checkbox
  auto-submitted its own form independently, so checking several in a
  row could race against each other's page reload and silently drop a
  change. They now save together via one form and an explicit Save
  button (`main.settings_providers_keyless_save`).
- Getting Started → "First search" required a manual page refresh to
  see whether the background search had finished. The page now polls
  itself every 5s while a `SearchRun` is in the `running` state, driven
  by a `data-poll` attribute the server sets from actual run status.
- Settings → Sources → "Pull now" (`settings_provider_pull`) saved new
  jobs but never created a `SearchRun` row, so a pull that found results
  never showed up in Settings → History. It now logs a run the same way
  a scheduled/full search does.
- Fit scores never got refreshed after a candidate profile edit —
  `run_auto_triage()` only scores jobs with no score yet, by design, so
  it silently skips everything already scored. Added a "Rescore all
  Saved jobs" action (Candidate Profile card, `/ai/run/rescore`) that
  clears existing Saved-job scores and re-runs triage against the
  current profile.
- Getting Started → "Resume & documents" marked itself done the moment
  the seeded placeholder `candidate_profile.md` existed on disk, even
  completely unedited — a plain non-empty check doesn't distinguish the
  shipped template from a real profile. It now requires the text to
  actually differ from the bundled template, have most of its bracket
  placeholders replaced, and clear a minimum length.

## [0.7.4] - 2026-07-12

### Added

- **Getting Started walkthrough** (`app/onboarding.py`, `docs/PLAN-onboarding.md`
  Phase 1): fresh installs are no longer dropped on an empty Dashboard. A
  persistent, re-entrant checklist (dashboard card + "Getting started" nav
  entry) walks through setup: who the install is for, an optional second
  account (now creatable in-app instead of env-vars only), AI setup with a
  privacy-first framing (local Ollama → free cloud tiers → Claude connector,
  or an explicit no-AI path), resume/document upload and online-profile links,
  search targets including target salary, job boards with the zero-key trio
  (Dice, The Muse, Jobicy) called out for instant results, and a guided first
  search with next steps. Step completion is derived from real app state so
  the checklist never drifts; every step is skippable and revisitable.
- Search setting **"Include remote jobs"** (`SearchConfig.include_remote`,
  default on): turning it off skips remote-only boards (Jobicy) in search runs.

## [0.7.3] - 2026-07-12

### Fixed

- `job-squire uninstall` tore down every registered instance (and, when the
  venv layout matched, the CLI itself and its PATH entry) with no top-level
  confirmation -- only per-instance data-keep and runtime-removal prompts
  existed, so the destructive part of the command ran unconditionally the
  moment it was invoked. It now asks "Uninstall job-squire?" first, defaulting
  to "no"; `--yes` still bypasses it for scripted use, same as every other
  prompt this command has.
- `job-squire uninstall` could report `Open a new terminal for the PATH
  change to take effect.` even when no PATH line was actually removed --
  that message printed unconditionally whenever the CLI's own venv was
  removed, regardless of whether `strip_path_line` found anything to strip.
  It's now conditioned on an rc file actually having changed, with an
  explicit "no PATH entry was found" message otherwise. Separately,
  `strip_path_line`'s directory match (`bin_dir`, derived from
  `sys.executable`) now falls back to comparing resolved paths, since
  `sys.executable` can come back through a symlink's real target rather
  than the literal path `bootstrap.sh` wrote -- the likely cause of the
  silent no-op in the first place.

## [0.7.2] - 2026-07-12

### Fixed

- `job-squire uninstall` aborted its entire run if any registered instance's
  data root had already been deleted outside the CLI (a removed scratch/verify
  directory, or a prior uninstall that died partway through) -- `compose_down`
  ran with `cwd` set to that missing directory, and `subprocess.Popen` raises
  `FileNotFoundError` before it can exec the runtime binary. `remove_instance`
  now skips the compose teardown when the root is already gone and proceeds to
  clear the registry entry, so one missing instance no longer blocks removal
  of the rest.

## [0.7.1] - 2026-07-12

### Fixed

- `bootstrap.sh` silently failed to put `job-squire`/`jobsquire` on `PATH`
  whenever the target rc file (`~/.zshrc`, `~/.bashrc`, or the `.profile`
  fallback) didn't already exist — which is the default state on a fresh
  macOS account, since macOS doesn't create `~/.zshrc` for you. `add_path_line`
  now creates the file (`>>` does this on its own) instead of skipping it.

### Added

- **AI privacy redaction** (`app/privacy.py`): personal
  identifiers (names, emails, phones, addresses, SSNs, LinkedIn URLs, clearance /
  work-authorization statements) are replaced with deterministic
  `{{PII:KIND_digest}}` placeholders before anything is sent to an AI provider,
  and swapped back in the results. Sensitive personal information that should not
  reach employers at all (health details, age signals, marital status) is stripped
  outbound and reported as coaching flags. Applies to all three AI paths: the API
  provider chain (`call_with_fallback`), manual-mode export/import, and every MCP
  tool. On by default; Settings → AI → Privacy adds a strict mode (also
  pseudonymize employer names/locations) and a local-provider toggle — local
  providers such as Ollama skip redaction by default since data never leaves the
  machine. Placeholder mappings are stored Fernet-encrypted in
  `DATA_DIR/privacy_vault.json`.
- `job-squire uninstall` — removes every registered instance, optionally the
  container runtime job-squire itself installed (`--remove-runtime`, never a
  runtime it only found already working), and the CLI's own venv and `PATH`
  entry. `--keep-data`/`--delete-data` and `--yes` mirror `remove`'s existing,
  safe-by-default flags. See `docs/job-squire-cli.md` ("Uninstalling").

## [0.7.0] - 2026-07-12

The last release in the `job-squire` CLI's deployment/lifecycle build-out:
documentation supersession and the rewritten user setup guide, now that
the whole CLI has landed
(create/start/stop/restart/status/list/remove/update/adopt/configure/backup/
restore/proxy/dns/tailscale).

**This is a pre-release.** The CLI's deployment/lifecycle command set is now
feature-complete, but hasn't yet had the broad real-world mileage across all
three deployment modes and both container runtimes that would justify
dropping the pre-release label.

### Changed

- `docs/deployment.md`, `docs/multi-instance.md`, and `docs/backup-restore.md`
  rewritten around the `job-squire` CLI as the primary interface — instance
  lifecycle, network-mode reverse-proxy/DNS/TLS provisioning, the instance
  registry, and the passphrase-encrypted backup archive — replacing the
  three-container/manual-script runbooks they previously described.
- `docs/Setup-Guide.md` rewritten for a first-time, non-technical operator
  around the one-line bootstrap, `job-squire create`, and the three
  deployment modes, rather than a manual `install.sh`/`docker compose` walkthrough.
- `docs/configuration.md` and `docs/architecture.md` updated for the CLI's
  per-instance directory layout and the now-permanent single-container
  topology.
- `README.md` and `docs/README.md` updated to lead with the CLI bootstrap
  instead of `install.sh` and the three-container compose.

### Fixed

- `job-squire query`'s group-level options (`--json`, `--instance`/`-i`) were
  silently unusable through the real `job-squire` entry point: `_LazyGroup`
  (`job_squire_cli/cli.py`) only overrode `list_commands`/`get_command`, so
  `job-squire query --instance NAME health` failed with "No such option
  '--instance'" and `job-squire query --help` omitted every group-level
  option, even though the same options worked fine in tests that invoked the
  real `query` group directly (never through the lazy wrapper). Found during
  this release's own end-to-end MCP verification. Fixed by having
  `_LazyGroup.get_params()` load and delegate to the real group's params.
- `job-squire proxy`'s fresh-SWAG-install path could never actually finish:
  a blank `--url` (the documented default, since DNS/TLS is deliberately a
  separate `job-squire dns` step) left SWAG's own `init-require-url` service
  waiting forever (`sleep infinity`), so nginx's real config was never
  generated from its `.sample` templates and every reload failed with
  `nginx: [emerg] open() ".../proxy.conf" failed`. Found during this
  release's own end-to-end network-mode dry run. Fixed by defaulting the SWAG
  `URL` env var to the instance's own hostname (still correct once DNS/TLS
  is configured for real) and by waiting for SWAG's init to actually
  populate its config before the first reload, rather than assuming the
  container being "up" means its entrypoint has finished.

### Removed

- The legacy three-container `docker-compose.yml` and `docker-compose.swag.yml`,
  now that the single-container image (`docker-compose.single.yml`) is
  proven in practice. Existing
  three-container installs move onto the single-container image with
  `job-squire adopt` or `scripts/adopt-single-container.sh`, both unaffected
  by this removal.
- `install.sh`, `update.sh`, `uninstall.sh`, and the `docs/install/` platform
  guides that walked through them — superseded by `bootstrap.sh`/`bootstrap.ps1`
  and the `job-squire create`/`update`/`remove` subcommands.

### Security

- `app/main.py`: the `/ai/task/<run_id>/poll` and `/ai/task/<run_id>/status`
  routes took `run_id` straight from the URL and used it to build a
  filesystem path (`os.path.exists`/`open`/`os.unlink`) with no validation,
  letting a logged-in user read or delete arbitrary files via path
  traversal. Fixed by validating `run_id` against its actual `uuid4().hex`
  shape and sanitizing the resulting filename with
  `werkzeug.utils.secure_filename()` (CodeQL `py/path-injection`, alerts
  #5/#6/#7).
- `job_squire_cli/ops/compose.py`: `data/.env` (holding `SECRET_KEY` and
  `ADMIN_PASSWORD`) was written with the default umask and only chmod'd to
  `0600` afterward, leaving a brief window where it could be world-readable.
  Now written with `0600` permissions from the moment of creation (CodeQL
  `py/clear-text-storage-sensitive-data`, alert #178).
- `Dockerfile`: pip inside the shipped image's `/opt/venv` is now upgraded
  right after venv creation, closing five known pip CVEs bundled in the base
  image's pip 25.0.1 (path traversal / arbitrary file overwrite via
  malicious wheel installs: CVE-2026-8643, CVE-2026-6357, CVE-2026-3219,
  CVE-2025-8869, CVE-2026-1703).
- Five additional CodeQL findings reviewed and dismissed as false
  positives rather than left open indefinitely: an open redirect in
  `app/auth.py` already guarded by `_is_safe_next()` since the repo's first
  commit, and four test-file-only assertions CodeQL misread as hardcoded
  secrets or unsanitized URLs.

## [0.6.1] - 2026-07-11

Continues the `job-squire` CLI's deployment/lifecycle build-out from 0.6.0.
The command grammar has been real and discoverable via `--help` since
0.6.0; this release is where most of it stops being a stub. Still a
pre-release: `backup`/`restore` are the only commands left unimplemented.
The three-container Docker Compose install documented in `docs/install/`
is unaffected.

### Added

- `job_squire_cli/ops/runtime.py`: container runtime detection and per-OS
  install with consent. Detects a working `docker`, `podman`,
  `orbstack`, or `colima` and reuses it, installing nothing. When none is
  present, proposes the per-OS default only with explicit consent: Podman
  rootless on Linux (package manager chosen from `/etc/os-release`), Podman
  machine on macOS (OrbStack as an opt-in fallback with its commercial-use
  threshold shown at that point), and Podman on WSL2 on Windows (Docker
  Desktop as the fallback, gated on a WSL2 check that guides
  `wsl --install` plus a reboot when missing). See `docs/job-squire-cli.md`
  ("Container runtime detection and install").
- `job_squire_cli/ops/registry.py`: the cross-platform instance registry
  — a per-user `instances.json` at the platform's config
  directory (`~/Library/Application Support/job-squire` on macOS,
  `~/.config/job-squire` on Linux, `%APPDATA%\job-squire` on Windows),
  holding only non-secret metadata (name, mode, runtime, data directory,
  ports, cookie name, public URL, created date). Instance names are
  sanitized to a safe slug with collision detection, and `status` can
  report drift between the registry and what a runtime inspect actually
  observes (a renamed/missing container, a deleted data directory).
- Real `create`, `start`, `stop`, `restart`, `status`, `list`, and `remove`
  commands, replacing their 0.6.0 stubs. `create` writes a
  self-contained per-instance directory (compose file, compose-level
  `.env`, `data/.env`), allocates a free local-mode port pair, generates a
  fresh `SECRET_KEY`, and brings the instance up on its recorded runtime,
  reprinting the app's own startup-guard `FATAL` reason and fix verbatim
  instead of a generic container error. `--import-from` copies non-secret
  settings from another registered instance, with `--copy-keys` as an
  explicit opt-in that decrypts with the source `SECRET_KEY` and
  re-encrypts with the destination's. `remove` always asks before deleting
  an instance's data directory and defaults to keeping it.
- `job-squire configure`: manages the local `jsq_mcp_` static
  MCP bearer token end to end (generate/rotate/revoke, optional TTL,
  loopback-only unless explicitly opted in on a network-reachable
  instance), and wires in an OAuth access token obtained elsewhere as the
  alternative. Persists each instance's MCP endpoint and token in the
  CLI's own per-user `mcp.json` (keyed by instance name, selected with
  `job-squire query --instance/-i`) rather than any Hermes token store.
- `job-squire update`: moves an instance to a new image
  version (`--version`, default `latest`) or rolls back to the image it
  was running before its last update (`--rollback`). The new image is
  pulled before anything about the running instance changes; only once
  that succeeds is the container stopped (`compose stop`, a graceful
  `SIGTERM` that s6 forwards so the app checkpoints its SQLite WAL first),
  the image swapped, and the container recreated. The previous image is
  recorded so a rollback can undo it, and each rollback swaps current and
  previous again.
- `job-squire adopt`: turns an existing three-container
  install's data directory into a registered, single-container instance
  in place, wrapping `scripts/adopt-single-container.sh`'s logic as a
  first-class command. Derives the instance name and cookie name from the
  install's own `INSTANCE_NAME`, keeps its existing `SECRET_KEY` so stored
  secrets stay decryptable, and only ever appends two behavior-parity
  lines to `data/.env` (`TRUST_PROXY=1`, `SESSION_COOKIE_SECURE=true`, each
  only if not already set) after backing it up — never rewriting or
  re-encrypting anything already there. `--up` (or the interactive prompt)
  then offers to bring the instance up on the single-container image and
  verify health, refusing if the old three-container stack still looks
  like it's running.

## [0.6.0] - 2026-07-11

First increment of the single-container / `DEPLOY_MODE` / `job-squire` CLI
deployment overhaul. This is a
pre-release: the CLI's deployment/lifecycle commands (`create`, `start`,
`update`, `backup`, ...) are structural placeholders that print "not
implemented yet" — the command grammar is real and discoverable via
`--help`, but real behavior lands incrementally in later releases. The
three-container Docker Compose install documented in `docs/install/` is
unaffected and remains the supported path until that CLI is complete.

### Added

- macOS install: OrbStack is now a supported container runtime alongside Podman
  and Colima. `install.sh` offers it as a third option (installs via
  `brew install --cask orbstack`, launches the app, and waits for the Docker
  engine), `uninstall.sh` tears it down, and it is documented in
  `docs/install/macos.md` and `docs/install/docker-vs-podman.md`.
- Single-container image: the web, worker, and MCP processes now also run as
  three s6-overlay longrun services inside one container on the LinuxServer
  Alpine base, with startup ordering, `SIGTERM` forwarding for WAL-safe
  shutdown, an aggregated healthcheck across all three services, and a new
  `docker-compose.single.yml`. The existing three-container compose is
  unchanged and stays supported during the migration.
- Multi-architecture image build (`linux/amd64` and `linux/arm64`) via
  `docker buildx`, with QEMU set up in CI.
- `DEPLOY_MODE` (`local` or `network`, default `local`): a preset that fills
  in granular, independently-overridable defaults — `TRUST_PROXY` (new) and
  `SESSION_COOKIE_SECURE` (existing) — rather than being read directly by
  application code.
- Startup safety guard: the app validates its effective deploy configuration
  at boot and refuses to start (or shows a persistent in-app banner, for
  risky-but-runnable cases) on unsafe combinations such as network mode
  without HTTPS/`TRUST_PROXY`, naming the offending variable and the fix in
  the log, the console, and — once the CLI lifecycle lands — on the command
  line.
- Local MCP static token hardened: `jsq_mcp_`-prefixed, 256-bit, Fernet-
  encrypted at rest, constant-time compared, loopback-only by default, with
  rotation (invalidating the previous value) and revocation.
- `adopt` helper and single-container migration path for turning an existing
  three-container data directory into a single-container instance without
  losing the `SECRET_KEY` or requiring a rewrite of existing env vars.
- `job-squire` CLI (`job_squire_cli/`, distribution name `job-squire-cli`):
  the old `jobsquire-cli` MCP query wrapper (`health`, `list`, `pipeline`,
  `contacts`, `job`, `contact`, `followups` — `overdue` renamed to
  `followups`, `stages`/`top` dropped) folds into this repo as one
  installable, decoupled from the Hermes `~/.hermes/` sidecar in favor of a
  self-contained MCP client. It gains a new deployment/lifecycle command
  group (`create`, `start`, `stop`, `restart`, `status`, `list`, `update`,
  `remove`, `configure`, `backup`, `restore`) namespaced apart from the
  query group's own `list` via `job-squire query list`. `job-squire` is the
  canonical entry point; `jobsquire` remains an alias. See
  `docs/job-squire-cli.md`.
- `bootstrap.sh` (macOS/Linux) and `bootstrap.ps1` (Windows): the one-line
  install for the CLI (`curl -fsSL .../bootstrap.sh | sh`, or
  `irm .../bootstrap.ps1 | iex`). Resolves the latest GitHub release by
  default or a pin via `JOBSQUIRE_VERSION`, pins the resolved tag to an
  immutable commit before installing, installs into an isolated per-user
  environment, and hands off to `job-squire create`.

### Changed

- Versioning: the app's `<VERSION>-<sha>` (OCI image tag) and the CLI's
  `<VERSION>+<sha>` (PEP 440 local version) are now explicitly documented as
  one `VERSION` file rendered two ways for two targets with different
  syntax rules, not two independent schemes — see `docs/job-squire-cli.md`
  ("Versioning") and the root `CLAUDE.md`.

## [0.5.0] - 2026-07-05

Initial public release: a self-hosted, two-user job-search assistant with
automated job discovery, full application tracking, and three independent AI
integration paths (manual, direct API, MCP connector).

Confirmed working on Ubuntu Server 24.04 LTS with Docker. macOS, Windows, and
Podman are documented in `docs/install/` but not yet verified end-to-end —
see the GitHub release notes.

### Added

- Automated job search across eight providers (Adzuna, Jooble, USAJOBS, The
  Muse, ZipRecruiter, Google Jobs via SerpApi, Dice, Jobicy) with dedup and
  per-provider cooldowns.
- Full application tracking funnel (`Saved` through `Hired`, plus terminal
  states), interview debriefs, recruiter/contact log, file attachments, and
  CSV export.
- AI integration: manual copy/paste export, direct multi-provider API calls
  (ranked chain with fallback), and a remote MCP server exposing 23 tools for
  live read/write by Claude Pro, Hermes Agent, or OpenClaw.
- Automatic Features: auto-triage after each search, daily follow-up drafts,
  weekly strategy review, ATS keyword gap analysis, rejection pattern alerts.
- `ai_fit_score` exposed in the `get_job` MCP tool.
- Semantic version (`VERSION` file) tracked alongside the build SHA.
- CycloneDX SBOM generation, committed to `sbom/` on every build.
- pytest suite covering migrations, crypto round-trips, auth/rate-limiting,
  MCP OAuth (PKCE, redirect_uri validation, token TTL, static key), and
  provider adapters (84 tests).
- Consolidated CI/CD pipeline (`.github/workflows/ci.yml`): ruff lint, tests
  under coverage floors, `pip-audit`, Docker build, Trivy scan (gates on
  fixable CRITICAL/HIGH before push), keyless cosign signing via GitHub OIDC,
  and SBOM attestation. Added CodeQL (Python SAST) and Dependabot (pip,
  GitHub Actions, Docker).
- `SECURITY.md` with a private vulnerability disclosure process and
  instructions for verifying a published image's signature and provenance.
- `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, and this changelog.
- Docker `HEALTHCHECK` in the Dockerfile (baseline for the web role), plus
  `healthcheck:` blocks for `job-squire-worker` and `job-squire-mcp` in both
  compose files. The worker has no HTTP endpoint, so it's checked via a new
  heartbeat file (`DATA_DIR/.worker_heartbeat`, touched every
  `HEARTBEAT_INTERVAL_MINUTES`, default 5) that's independent of the search
  schedule — a stale heartbeat means the process died or wedged, not that
  search is merely idle. The same signal is now surfaced in-app (Dashboard
  banner + Settings → History tab), not just `docker ps`.
- `docs/backup-restore.md`, `scripts/backup.sh`, and `scripts/restore.sh`: a
  WAL-safe hot-backup procedure (SQLite's Online Backup API via stdlib
  `sqlite3`, with an integrity check before the archive is written) plus a
  tested restore procedure and post-restore verification checklist. Replaces
  the untested "just tar the data folder" note in `.env.example`/
  `deployment.md`, which could produce an inconsistent snapshot under WAL mode.
- Self-service password change at `/account` (linked from the username in the
  header) for both the admin and user accounts. Requires the current password;
  rate-limited like login. Previously the only way to rotate a password was
  editing env vars and restarting with `RESET_UIDS_AND_PWDS_ON_START`.
- One-click backup download: Settings → Backup builds the same WAL-safe
  archive `scripts/backup.sh` produces (DB snapshot + `uploads/` +
  `candidate_profile.md` + `oauth_tokens.json`, optionally `.env`) and streams
  it straight from the browser — no shell/`docker exec` access needed just to
  grab a backup. Restore is still a CLI step (`scripts/restore.sh`): a safe
  restore has to stop all three containers before the data directory is
  replaced, which this app has no way to do to itself.
- International location support: Search Settings has a new Country field
  (ISO 3166-1 alpha-2, default `US`). Outside the US, the "City, ST" location
  format is no longer required — any non-empty location works. Adzuna and
  Google Jobs now use the configured country instead of a hardcoded `us`;
  Adzuna requests are skipped with a clear message if the configured country
  isn't one it supports (AT, AU, BR, CA, DE, FR, GB, IN, IT, MX, NL, PL, RU,
  SG, US, ZA). USAJOBS remains US-federal-only regardless of this setting.
  Non-US operators should also set `SCHEDULE_TZ` explicitly — `timezones.py`'s
  location-based lookup only covers US states and otherwise falls back to UTC.

### Fixed

- Settings routes (SMTP credentials, provider keys, Anthropic key, MCP key,
  candidate profile) are now restricted to the admin account; previously only
  job deletion enforced `admin_required`.
- OAuth access-token store (`oauth_tokens.json`) is now encrypted at rest
  instead of plaintext.
- 17 known CVEs closed by bumping pinned dependencies to their minimum fixed
  versions: Flask 3.0.3 to 3.1.3, Werkzeug 3.0.3 to 3.1.6, requests 2.32.3 to
  2.33.0, cryptography 42.0.8 to 48.0.1, Markdown 3.7 to 3.8.1, mcp 1.12.4 to
  1.23.0.
- `notify.py` module-level `html` import was shadowed by a same-named local
  variable in `build_digest()` and `build_error_report()`, raising
  `UnboundLocalError` on every `html.escape()` call in those functions. This
  silently broke search-digest and error-report emails whenever SMTP
  notifications were enabled.
- Code-scanning upload (Trivy SARIF, CodeQL) no longer fails the whole CI
  pipeline now that the repository is public and code scanning is live.
- Docs undercounted the MCP server at 22 tools (16 core + 6 routine-support)
  and never listed `update_job_notes` anywhere — corrected to 23 tools (17
  core + 6 routine-support) in `README.md`, `docs/README.md`,
  `docs/mcp-connector.md`, `docs/mcp-setup-guide.md`, `docs/API-Reference.md`,
  and `docs/code-reference.md`.

### Changed

- Removed unused imports, unused variables, and one ambiguous name flagged by
  the new lint gate.
