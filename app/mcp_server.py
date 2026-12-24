# Copyright (C) 2026 D. Brandmeyer
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
"""Remote MCP server exposing Job Squire to the user's Claude as a custom connector.

Transport: Streamable HTTP (claude.ai custom connectors).
Auth:      Two methods, both use Authorization: Bearer <token>:
           1. OAuth 2.0 Authorization Code + PKCE — required by Claude's connector
              handshake.  The user signs in on the /authorize page; Claude stores
              the resulting Bearer token and sends it on every MCP call.
           2. Static API key — generated on the Settings page (AI Analysis > Claude
              tab), stored Fernet-encrypted in AIConfig.mcp_api_key_enc.  Intended
              for scripts and non-Claude tools that can't do OAuth's browser
              redirect.  Loopback-only by default; see app/mcp_auth.py for the
              full token spec and the network-reachability rule.

Run:  python -m app.mcp_server      (listens on 0.0.0.0:9000)
"""

import base64
import functools
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import logging
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from werkzeug.security import check_password_hash, generate_password_hash

_login_failures: dict = {}   # ip -> list of failure timestamps
_LOGIN_MAX_FAILURES = 5
_LOGIN_FAILURE_WINDOW = 600  # seconds

# SEC-12 (2026-09-08 audit): the OAuth /authorize login check used to look up
# the user first and only call check_password_hash() when one was found --
# an unknown username short-circuited before ever hashing, making its
# response measurably faster than a known-username/wrong-password attempt
# and turning response time into a username-enumeration oracle. Hashing
# against this fixed dummy on every unknown-username attempt makes both
# paths do the same expensive work regardless of whether the account exists.
_DUMMY_PASSWORD_HASH = generate_password_hash("_sec12-dummy-hash-never-matches-a-real-password_")


def _login_rate_ok(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _login_failures.get(ip, []) if now - t < _LOGIN_FAILURE_WINDOW]
    _login_failures[ip] = recent
    return len(recent) < _LOGIN_MAX_FAILURES


def _record_login_failure(ip: str) -> None:
    _login_failures.setdefault(ip, []).append(time.time())


_log = logging.getLogger(__name__)

from . import create_app
from . import privacy
from .ai import apply_analysis, build_export_dict
from .crypto import dump_encrypted_json, load_encrypted_json
from .db_utils import commit
from .employment import preference_text
from .extensions import db
from .mcp_auth import verify_static_token
from .models import AIConfig, AIInsight, CandidateAsset, Contact, Interview, Job, JobNote, KitConfig, SearchConfig, Submission

flask_app = create_app()

# MCPServer's DNS-rebinding protection validates the Host header against an
# explicit allowlist.  We run behind SWAG, so Claude's requests arrive with the
# public hostname.  List all hosts that may appear: the public subdomain, plus
# localhost variants for local testing.  Protection stays ON — we just tell it
# which hosts are legitimate.
_MCP_PORT = int(os.environ.get("MCP_PORT", "9000"))
_PUBLIC_HOST = os.environ.get("PUBLIC_MCP_HOST", "")
if not _PUBLIC_HOST:
    _PUBLIC_HOST = f"localhost:{_MCP_PORT}"
    _log.warning("PUBLIC_MCP_HOST is not set — falling back to localhost:%d. Set this in production.", _MCP_PORT)
_transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[
        _PUBLIC_HOST,
        f"{_PUBLIC_HOST}:443",
        "localhost",
        f"localhost:{_MCP_PORT}",
        "127.0.0.1",
        f"127.0.0.1:{_MCP_PORT}",
    ],
    allowed_origins=[
        f"https://{_PUBLIC_HOST}",
        "https://claude.ai",
    ],
)
# mcp 2.x moved transport params (stateless_http, transport_security) off the
# constructor and onto streamable_http_app() -- see where _inner is built below.
mcp = MCPServer("JobSquire")


def _ptool():
    """``mcp.tool()`` plus the PII/SPI privacy boundary.

    Every tool result is redacted before it leaves the server, so the AI on the
    other end sees placeholders (``{{PII:NAME_…}}``) instead of identifiers, and
    SPI/PHI is stripped. Placeholders arriving in tool *arguments* (Claude writes
    drafts containing the placeholders it was shown) are rehydrated before the
    wrapped tool runs, so the database only ever stores real values.

    Gated on AIConfig.redaction_enabled — there is no "trusted Claude" exception;
    MCP is treated like any other transmission path.
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with flask_app.app_context():
                if not privacy.redaction_enabled():
                    return fn(*args, **kwargs)
                args = [privacy.rehydrate_obj(a) for a in args]
                kwargs = privacy.rehydrate_obj(kwargs)
                result = fn(*args, **kwargs)
                return privacy.redact_obj(result)
        return mcp.tool()(wrapper)
    return deco

# ---------------------------------------------------------------------------
# OAuth stores
# ---------------------------------------------------------------------------
# _clients and _codes are in-memory only: clients re-register each session
# and codes expire in 10 minutes, so persistence adds no value.
_clients: dict = {}     # client_id -> {redirect_uris}
_codes: dict = {}       # code -> {client_id, redirect_uri, code_challenge, exp}
_MAX_CLIENTS = 500       # cap on open dynamic client registration (SEC-02)

_register_attempts: dict = {}   # ip -> list of registration timestamps (SEC-02)
_REGISTER_MAX_PER_WINDOW = 10
_REGISTER_WINDOW = 600  # seconds


def _register_rate_ok(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _register_attempts.get(ip, []) if now - t < _REGISTER_WINDOW]
    _register_attempts[ip] = recent
    return len(recent) < _REGISTER_MAX_PER_WINDOW


def _record_register_attempt(ip: str) -> None:
    _register_attempts.setdefault(ip, []).append(time.time())

# Access tokens ARE persisted to DATA_DIR/oauth_tokens.json so they survive
# container restarts (30-day TTL means a restart would otherwise force re-auth).
#
# SECURITY NOTE: the token store is ENCRYPTED at rest. The whole JSON document
# is Fernet-encrypted with the SECRET_KEY-derived key (see crypto.py) and written
# atomically as chmod 0600, so a raw read of DATA_DIR/oauth_tokens.json does not
# yield usable Bearer tokens. Defense in depth still applies: cryptographically
# random 48-byte tokens, a finite TTL, and restrictive permissions on DATA_DIR
# (non-root owner, chmod 700). A legacy plaintext file from an older version is
# read once for backward compatibility and re-encrypted on the next write.
_TOKEN_TTL = 3600 * 24 * 30   # 30 days


def _token_store_path() -> str:
    return os.path.join(flask_app.config.get("DATA_DIR", "/data"), "oauth_tokens.json")


def _load_tokens() -> dict:
    path = _token_store_path()
    secret = flask_app.config.get("SECRET_KEY", "")
    data = load_encrypted_json(path, secret, default={})
    # Prune expired tokens on load.
    now = time.time()
    return {k: v for k, v in data.items() if v.get("exp", 0) > now}


def _save_tokens(tokens: dict) -> None:
    path = _token_store_path()
    secret = flask_app.config.get("SECRET_KEY", "")
    now = time.time()
    live = {k: v for k, v in tokens.items() if v.get("exp", 0) > now}
    try:
        dump_encrypted_json(path, secret, live)
    except OSError as exc:
        _log.warning("Could not save OAuth tokens to %s: %s", path, exc)


with flask_app.app_context():
    _tokens: dict = _load_tokens()

# SEC-06: the /mcp bearer-token path used to unconditionally _load_tokens()
# (decrypting oauth_tokens.json from disk) on every single request, so that a
# revocation made by the main Flask web process -- which edits
# oauth_tokens.json directly -- takes effect on this process without a
# restart. That property is worth keeping, but re-reading and decrypting on
# every request is wasteful. Cache the reload for a couple of seconds instead;
# a revocation made on disk by another process still lands within that
# window. Revocations made through this process's own _handle_revoke mutate
# _tokens directly and are visible immediately regardless of this cache --
# _refresh_tokens_cache only *skips* a reload when the cache is fresh, it
# never overwrites _tokens with stale data.
_TOKENS_CACHE_TTL = 2.0  # seconds
_tokens_cache_time = 0.0


def _refresh_tokens_cache() -> None:
    global _tokens_cache_time
    now = time.time()
    if (now - _tokens_cache_time) < _TOKENS_CACHE_TTL:
        return
    _tokens.clear()
    _tokens.update(_load_tokens())
    _tokens_cache_time = now


def _match_bearer_token(bearer: str) -> str | None:
    """Find bearer in _tokens via hmac.compare_digest against every stored
    token, instead of a plain `in` dict-membership check (SEC-12, 2026-09-08
    audit) -- returns the matching stored token, or None. `_tokens` holds
    live OAuth-issued tokens (typically few, short-lived), so the linear
    scan this requires is cheap; the static single-secret MCP API key path
    (app/mcp_auth.py:verify_static_token) already used compare_digest."""
    if not bearer:
        return None
    for candidate in _tokens:
        if hmac.compare_digest(bearer, candidate):
            return candidate
    return None


# PERF-04 (2026-09-08 audit): the static-key path used to write
# mcp_api_key_last_used_at + commit() on every single MCP call, even
# though the field is only ever read back as an operator-facing "last
# used" timestamp (precision to the minute is more than enough) --
# unconditionally committing on every request added real, unnecessary
# write load for no visible benefit. Same in-memory-throttle shape as
# _TOKENS_CACHE_TTL above (a process-local timer, not a DB-backed lock);
# each worker process throttles independently, which just means an
# instance with N workers commits at most N times per window instead of
# once per request.
_LAST_USED_WRITE_THROTTLE = 300.0  # seconds (5 minutes)
_last_used_write_time = 0.0


def _should_write_last_used() -> bool:
    global _last_used_write_time
    now = time.time()
    if (now - _last_used_write_time) < _LAST_USED_WRITE_THROTTLE:
        return False
    _last_used_write_time = now
    return True


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

@_ptool()
def get_pipeline() -> dict:
    """Return the user's full job-search pipeline and all interview debriefs, for analysis."""
    with flask_app.app_context():
        return build_export_dict()


@_ptool()
def list_jobs(status: str = "") -> list:
    """List jobs, optionally filtered by status (e.g. 'Applied', 'Interview', 'Saved')."""
    with flask_app.app_context():
        q = Job.query
        if status:
            q = q.filter(Job.status == status)
        return [
            {"id": j.id, "company": j.company, "title": j.title, "status": j.status,
             "location": j.location, "url": j.url,
             "employment_type": j.employment_type,
             "date_applied": str(j.date_applied) if j.date_applied else None,
             "ai_fit_score": j.ai_fit_score,
             "created_at": str(j.created_at)[:10] if j.created_at else None}
            for j in q.order_by(Job.updated_at.desc()).all()
        ]


@_ptool()
def get_job(job_id: int) -> dict:
    """Get full detail for one job, including notes, AI fit score, and interview debriefs."""
    with flask_app.app_context():
        j = db.session.get(Job, job_id)
        if not j:
            return {"error": f"no job with id {job_id}"}
        return {
            "id": j.id, "company": j.company, "title": j.title, "location": j.location,
            "work_mode": j.work_mode, "employment_type": j.employment_type,
            "job_preferences": preference_text(db.session.get(SearchConfig, 1)),
            "status": j.status, "source": j.source, "url": j.url,
            "salary": j.salary, "ai_fit_score": j.ai_fit_score,
            "date_applied": str(j.date_applied) if j.date_applied else None,
            "follow_up_date": str(j.follow_up_date) if j.follow_up_date else None,
            "contact_name": j.contact_name, "contact_email": j.contact_email,
            "notes": j.notes or "", "ai_analysis": j.ai_analysis or "",
            "interviews": [
                {"date": str(iv.interview_date) if iv.interview_date else None,
                 "round": iv.round_type, "format": iv.interview_format,
                 "self_rating": iv.self_rating, "questions_asked": iv.questions_asked,
                 "went_well": iv.went_well, "to_improve": iv.to_improve, "notes": iv.notes}
                for iv in j.interviews
            ],
        }


@_ptool()
def get_candidate_profile() -> str:
    """Return the user's master profile (background, skills, experience) for tailoring documents."""
    with flask_app.app_context():
        path = os.path.join(flask_app.config["DATA_DIR"], "candidate_profile.md")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return "(candidate profile not available)"


@_ptool()
def save_candidate_profile(profile_markdown: str) -> dict:
    """Save an updated candidate profile back to Job Squire.

    Call this after generating a new or revised profile from uploaded documents.
    profile_markdown: the complete updated profile in Markdown format.
    Returns a confirmation dict on success, or an error dict on failure.
    """
    with flask_app.app_context():
        path = os.path.join(flask_app.config["DATA_DIR"], "candidate_profile.md")
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write((profile_markdown or "").rstrip())
            return {
                "ok": True,
                "message": "Candidate profile saved. It will be used for all future application kits.",
            }
        except OSError as exc:
            return {"error": f"Could not write profile: {exc}"}


@_ptool()
def save_resume_draft(resume_markdown: str, profile_facts: str = "") -> dict:
    """Save a resume built during the Getting Started resume-interview routine.

    Call this once, at the end of the interview, after the candidate has
    confirmed the draft is ready. resume_markdown is the complete final
    resume in markdown. profile_facts is an optional short plain-text
    summary of background worth folding into the candidate profile (target
    roles, years of experience, top skills) — leave blank if there's nothing
    new beyond what's already in the resume.

    Upserts the single "Resume" candidate asset (distinct from an uploaded
    "Base Resume") — running this again replaces the previous draft.
    Returns {"ok": True, "asset_id": ...} or an error dict.
    """
    with flask_app.app_context():
        from .onboarding import save_resume_draft as _save
        return _save(resume_markdown, profile_facts, created_by="Claude (MCP)")


@_ptool()
def get_candidate_assets(kind: str = "") -> list:
    """List the candidate's master documents (resume, recommendation letters, certs, etc.).

    Optionally filter by kind: 'Base Resume', 'Recommendation Letter',
    'Cover Letter Template', 'Certification', 'Portfolio', or 'Other'.

    Returns metadata for each asset plus a download URL. Use these when building
    application kits, tailoring documents, or advising on the user's credentials.
    Text-based files (.txt, .md) include their full content in the 'content' field;
    binary files (PDF, DOCX) return an empty 'content' — fetch via the download URL
    or reference the file description in 'notes'.

    kind="Resume" ("Custom Resume" in the UI) can have multiple entries --
    different resume variants the candidate has saved over time. Exactly one
    has is_base=true; prefer that one when tailoring or answering "what's
    their resume say" unless the candidate specifically asks about a
    different variant (by label).
    """
    with flask_app.app_context():
        q = CandidateAsset.query
        if kind:
            q = q.filter(CandidateAsset.kind == kind)
        assets = q.order_by(CandidateAsset.kind.asc(), CandidateAsset.uploaded_at.desc()).all()
        upload_dir = flask_app.config["UPLOAD_DIR"]
        result = []
        for a in assets:
            content = ""
            if a.original_name.rsplit(".", 1)[-1].lower() in ("txt", "md") if "." in a.original_name else False:
                try:
                    path = os.path.join(upload_dir, a.stored_name)
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        content = fh.read()
                except OSError:
                    content = ""
            result.append({
                "id": a.id,
                "kind": a.kind,
                "label": a.label,
                "display_name": a.display_name,
                "original_name": a.original_name,
                "content_type": a.content_type,
                "size_kb": a.size_kb,
                "notes": a.notes,
                "uploaded_at": str(a.uploaded_at.date()),
                "content": content,
                "is_base": bool(a.is_base) if a.kind == "Resume" else None,
            })
        return result


@_ptool()
def add_jobs(jobs: list) -> dict:
    """Add job postings Claude found (via its own Indeed/ZipRecruiter connectors) to the
    Job Squire as 'Saved', skipping duplicates.

    Each item should be an object with as many of these fields as available:
    {"title", "company", "location", "url", "salary", "source", "external_id", "description",
    "employment_type"}. employment_type is "Full-time", "Part-time", "Contract" or "Temporary"
    as the posting states it; omit it if the posting does not say.
    'source' is the board name (e.g. 'indeed'); 'external_id' is that board's job id if known.
    Returns how many were created versus skipped as duplicates.
    """
    from .search import ingest_jobs
    with flask_app.app_context():
        created, skipped = ingest_jobs(jobs or [], created_by="Claude (MCP)")
        return {"created": len(created), "skipped": skipped, "ids": [j.id for j in created]}


@_ptool()
def get_search_targets() -> dict:
    """Return the user's target job titles and location, so Claude knows what to search for.

    `employers` lists companies the user is watching; also look for openings at each,
    matching `employer_keywords` (their search titles when that is empty).
    """
    from . import watchlist
    with flask_app.app_context():
        cfg = db.session.get(SearchConfig, 1)
        if not cfg:
            return {"titles": [], "location": ""}
        watch = watchlist.load_settings(cfg.watchlist)
        return {"titles": cfg.title_list, "location": cfg.location,
                "radius_miles": cfg.radius_miles, "min_salary": cfg.min_salary,
                "employment_preference": cfg.employment_preference or "any",
                "job_preferences": preference_text(cfg),
                "employers": [c["name"] for c in watchlist.companies(watch)],
                "employer_keywords": watchlist.lines(watch["keywords"])}


@_ptool()
def save_analysis(overall_summary: str, recommendations: list, jobs: list) -> dict:
    """Save analysis back to Job Squire.

    overall_summary: a short summary string.
    recommendations: a list of concrete recommendation strings.
    jobs: a list of {"id": <job id>, "analysis": <text>} objects.
    Returns how many jobs were updated.
    """
    with flask_app.app_context():
        parsed = {"overall_summary": overall_summary,
                  "recommendations": recommendations or [],
                  "jobs": jobs or []}
        updated, missing = apply_analysis(parsed, created_by="Claude (MCP)")
        return {"updated": updated, "skipped": missing}


@_ptool()
def get_kit_instructions() -> str:
    """Return the full step-by-step instructions for building an application kit.

    Call this first when the user asks you to build an application kit for a job.
    Follow every step in the returned instructions exactly, in order.
    """
    from .kits import render_kit_instructions
    with flask_app.app_context():
        kit_cfg = db.session.get(KitConfig, 1)
        search_cfg = db.session.get(SearchConfig, 1)
        instructions = render_kit_instructions(
            kit_cfg.fit_salary_floor if kit_cfg else None,
            (search_cfg.location if search_cfg else "") or "",
        )
        preferences = preference_text(search_cfg)
        return f"{instructions}\n\n{preferences}" if preferences else instructions


@_ptool()
def update_job_notes(job_id: int, notes: str) -> dict:
    """Replace the notes/description on a job record.

    Use this to save a full job description fetched from the posting URL,
    replacing a short imported snippet.  Pass the plain-text body of the
    job posting — responsibilities, qualifications, and about-the-company.
    Strip navigation, ads, and other page chrome before saving.

    job_id: the integer job ID.
    notes:  the full description text to store.
    Returns the job company and title on success, or an error dict.
    """
    with flask_app.app_context():
        j = db.session.get(Job, job_id)
        if not j:
            return {"error": f"no job with id {job_id}"}
        j.notes = (notes or "").strip()
        commit()
        return {"ok": True, "job_id": job_id, "company": j.company, "title": j.title,
                "message": f"Notes updated for {j.company} — {j.title}."}


@_ptool()
def save_kit(job_id: int, kit_markdown: str) -> dict:
    """Save a completed application kit (tailored resume, cover letter, emails, etc.) back to a
    specific job record.

    job_id:       the integer ID embedded in the kit file header.
    kit_markdown: the full markdown output Claude produced — all five sections.

    On save the kit is ATS-cleaned (em-dashes, curly quotes, and fancy bullets become
    plain ASCII), and the Tailored Resume and Cover Letter sections are auto-attached
    to the job as PDF files.

    Returns the job company and title on success, or an error dict.
    """
    from datetime import datetime as _dt, timezone
    from .kit_export import ats_clean, sync_kit_attachments
    with flask_app.app_context():
        j = db.session.get(Job, job_id)
        if not j:
            return {"error": f"no job with id {job_id}"}
        j.kit_output = ats_clean(kit_markdown)
        j.kit_generated_at = _dt.now(timezone.utc)
        commit()
        result = {"ok": True, "job_id": job_id, "company": j.company, "title": j.title,
                  "message": f"Kit saved to job record for {j.company} — {j.title}."}

        # Auto-export the resume and cover letter as PDF attachments.
        docs = sync_kit_attachments(j)
        if docs:
            result["attachments_created"] = docs
            result["message"] += f" Saved {', '.join(docs)} as PDF attachment(s)."

        # Feature 4: Auto-run ATS gap analysis if API mode is enabled.
        _run_ats_after_kit(j)

        return result


def _run_ats_after_kit(job):
    """Feature 4: Run ATS keyword gap analysis after a kit is saved.

    Called from save_kit(). Silently skips if API mode is not configured.
    Runs inside the caller's existing app context.
    """
    try:
        from .models import AIConfig
        cfg = db.session.get(AIConfig, 1)
        if not cfg or not cfg.api_enabled:
            return
        secret = flask_app.config.get("SECRET_KEY", "")
        from .crypto import decrypt as _dec
        api_key = _dec(secret, cfg.api_key_enc or "").strip()
        if not api_key:
            return
        model = (cfg.triage_model or "claude-haiku-4-5").strip()
        from .ai import run_ats_analysis, _load_candidate_profile
        profile = _load_candidate_profile()
        run_ats_analysis(job, profile, api_key, model)
        _log.info("ATS gap analysis auto-run for job %d", job.id)
    except Exception:  # noqa: BLE001
        _log.exception("ATS auto-analysis failed for job %d", job.id)


@_ptool()
def set_follow_up(job_id: int, days_out: int = 6) -> dict:
    """Set a follow-up reminder on a job record.

    Calculates follow_up_date as today + days_out calendar days and saves it.
    Returns the job_id and the date that was set, or an error dict if not found.
    """
    from datetime import datetime as _dt, timedelta, timezone
    with flask_app.app_context():
        j = db.session.get(Job, job_id)
        if not j:
            return {"error": f"no job with id {job_id}"}
        date = _dt.now(timezone.utc).date() + timedelta(days=days_out)
        j.follow_up_date = date
        commit()
        return {"ok": True, "job_id": job_id, "follow_up_date": str(date)}


@_ptool()
def list_contacts(contact_type: str = "") -> list:
    """List the user's recruiter / staffing-agency / networking contacts.

    Optionally filter by type: 'Recruiter', 'Staffing Agency', 'Hiring Manager',
    'Networking', or 'Reference'. Returns each contact with their open-submission count.
    """
    with flask_app.app_context():
        q = Contact.query
        if contact_type:
            q = q.filter(Contact.contact_type == contact_type)
        return [
            {"id": c.id, "name": c.name, "agency": c.agency, "type": c.contact_type,
             "title": c.title, "email": c.email, "phone": c.phone,
             "linkedin_url": c.linkedin_url,
             "last_contacted": str(c.last_contacted) if c.last_contacted else None,
             "follow_up_date": str(c.follow_up_date) if c.follow_up_date else None,
             "open_submissions": len(c.open_submissions)}
            for c in q.order_by(Contact.name.asc()).all()
        ]


@_ptool()
def get_contact(contact_id: int) -> dict:
    """Get one contact with their full submission history (who submitted the user where)."""
    with flask_app.app_context():
        c = db.session.get(Contact, contact_id)
        if not c:
            return {"error": f"no contact with id {contact_id}"}
        return {
            "id": c.id, "name": c.name, "agency": c.agency, "type": c.contact_type,
            "title": c.title, "email": c.email, "phone": c.phone,
            "linkedin_url": c.linkedin_url, "notes": c.notes or "",
            "last_contacted": str(c.last_contacted) if c.last_contacted else None,
            "follow_up_date": str(c.follow_up_date) if c.follow_up_date else None,
            "submissions": [
                {"id": s.id, "company": s.company, "role_title": s.role_title,
                 "status": s.status, "job_id": s.job_id,
                 "submitted_date": str(s.submitted_date) if s.submitted_date else None,
                 "follow_up_date": str(s.follow_up_date) if s.follow_up_date else None,
                 "notes": s.notes or ""}
                for s in c.submissions
            ],
        }


@_ptool()
def add_contact(name: str, agency: str = "", contact_type: str = "Recruiter",
                title: str = "", email: str = "", phone: str = "",
                linkedin_url: str = "", notes: str = "") -> dict:
    """Add a recruiter / staffing-agency / networking contact to Job Squire.

    name is required. contact_type is one of 'Recruiter', 'Staffing Agency',
    'Hiring Manager', 'Networking', 'Reference' (defaults to 'Recruiter').
    Returns the new contact id.
    """
    from .search import _http_url
    with flask_app.app_context():
        c = Contact(
            name=(name or "").strip(),
            agency=(agency or "").strip(),
            contact_type=contact_type or "Recruiter",
            title=(title or "").strip(),
            email=(email or "").strip(),
            phone=(phone or "").strip(),
            linkedin_url=_http_url(linkedin_url),
            notes=notes or "",
            created_by="Claude (MCP)",
        )
        if not c.name:
            return {"error": "name is required"}
        db.session.add(c)
        commit()
        return {"id": c.id, "name": c.name}


@_ptool()
def log_submission(contact_id: int = 0, company: str = "", role_title: str = "",
                   job_id: int = 0, status: str = "Submitted",
                   submitted_date: str = "", notes: str = "") -> dict:
    """Log that a recruiter/agency submitted the user for a specific role.

    contact_id is the recruiter who submitted him (0 if unknown). Provide company and
    role_title, or a job_id to link an existing tracked job. status is one of
    'Submitted', 'Screening', 'Interviewing', 'Offer', 'Placed', 'Rejected',
    'Withdrawn', 'No Response'. submitted_date is 'YYYY-MM-DD' (optional).
    """
    from datetime import date as _date
    with flask_app.app_context():
        sd = None
        if submitted_date:
            try:
                sd = _date.fromisoformat(submitted_date.strip())
            except ValueError:
                return {"error": "submitted_date must be YYYY-MM-DD"}
        company = (company or "").strip()
        role_title = (role_title or "").strip()
        linked_job = db.session.get(Job, job_id) if job_id else None
        if linked_job:
            company = company or linked_job.company
            role_title = role_title or linked_job.title
        s = Submission(
            contact_id=contact_id or None,
            job_id=job_id or None,
            company=company,
            role_title=role_title,
            status=status or "Submitted",
            submitted_date=sd,
            notes=notes or "",
            created_by="Claude (MCP)",
        )
        db.session.add(s)
        commit()
        return {"id": s.id, "contact_id": s.contact_id, "company": s.company,
                "role_title": s.role_title, "status": s.status}


# ---------------------------------------------------------------------------
# Phase 2: Pro routine support tools
# ---------------------------------------------------------------------------

@_ptool()
def list_unanalyzed_jobs(limit: int = 20) -> list:
    """Return Saved jobs that have no AI fit score yet — used by the New Job Triage routine.

    Returns up to `limit` jobs (default 20). Each item includes id, title, company,
    location, salary, source, url, and the notes/description so the triage routine
    can score fit without a separate get_job call for each one.
    """
    with flask_app.app_context():
        q = (Job.query
             .filter(Job.status == "Saved")
             .filter((Job.ai_fit_score == None) | (Job.ai_fit_score == 0))  # noqa: E711
             .order_by(Job.created_at.desc())
             .limit(max(1, min(limit, 50))))
        return [
            {"id": j.id, "title": j.title, "company": j.company,
             "location": j.location, "salary": j.salary, "source": j.source,
             "employment_type": j.employment_type,
             "url": j.url, "notes": (j.notes or "")[:600]}
            for j in q.all()
        ]


@_ptool()
def set_job_fit(job_id: int, score: int, reason: str) -> dict:
    """Save an AI fit score and brief reasoning to a job record.

    score: integer 1-10 (1=very poor fit, 10=perfect match).
    reason: 1-3 sentence explanation of the score.
    Returns the job id and saved score, or an error dict.
    """
    with flask_app.app_context():
        j = db.session.get(Job, job_id)
        if not j:
            return {"error": f"no job with id {job_id}"}
        j.ai_fit_score = max(1, min(10, int(score)))
        j.ai_fit_reason = (reason or "").strip()
        commit()
        return {"ok": True, "job_id": job_id, "score": j.ai_fit_score}


@_ptool()
def list_overdue_followups() -> dict:
    """Return all jobs and recruiter submissions where a follow-up is overdue
    and no follow-up draft has been written yet.

    Returns two lists:
      jobs: active jobs where follow_up_date <= today and followup_draft is blank.
      submissions: active submissions where follow_up_date <= today.
    """
    from datetime import date as _date
    with flask_app.app_context():
        from .models import ACTIVE_STATUSES, ACTIVE_SUBMISSION_STATUSES, Submission
        today = _date.today()

        overdue_jobs = (
            Job.query
            .filter(Job.status.in_(list(ACTIVE_STATUSES)))
            .filter(Job.follow_up_date != None)  # noqa: E711
            .filter(Job.follow_up_date <= today)
            .filter((Job.followup_draft == None) | (Job.followup_draft == ""))  # noqa: E711
            .order_by(Job.follow_up_date.asc())
            .all()
        )

        overdue_subs = (
            Submission.query
            .filter(Submission.status.in_(list(ACTIVE_SUBMISSION_STATUSES)))
            .filter(Submission.follow_up_date != None)  # noqa: E711
            .filter(Submission.follow_up_date <= today)
            .order_by(Submission.follow_up_date.asc())
            .all()
        )

        return {
            "jobs": [
                {"id": j.id, "title": j.title, "company": j.company,
                 "status": j.status, "follow_up_date": str(j.follow_up_date),
                 "contact_name": j.contact_name, "contact_email": j.contact_email,
                 "date_applied": str(j.date_applied) if j.date_applied else None}
                for j in overdue_jobs
            ],
            "submissions": [
                {"id": s.id, "company": s.company, "role_title": s.role_title,
                 "status": s.status, "follow_up_date": str(s.follow_up_date),
                 "job_id": s.job_id,
                 "contact": ({"name": s.contact.name, "agency": s.contact.agency,
                               "email": s.contact.email} if s.contact else None)}
                for s in overdue_subs
            ],
        }


@_ptool()
def save_followup_draft(job_id: int, email_text: str) -> dict:
    """Save an AI-drafted follow-up email to a job record.

    job_id: the job this follow-up is for.
    email_text: the full draft email including subject line.
    Returns confirmation or an error dict.
    """
    with flask_app.app_context():
        j = db.session.get(Job, job_id)
        if not j:
            return {"error": f"no job with id {job_id}"}
        j.followup_draft = (email_text or "").strip()
        commit()
        return {"ok": True, "job_id": job_id, "company": j.company, "title": j.title}


@_ptool()
def save_interview_prep(job_id: int, prep_notes: str) -> dict:
    """Save an AI-generated interview prep guide to the most recent interview record for a job.

    If no interview record exists yet for this job, saves the notes to the job's
    general notes field instead and returns a warning.

    job_id: the job being prepped for.
    prep_notes: the full prep guide text.
    """
    with flask_app.app_context():
        j = db.session.get(Job, job_id)
        if not j:
            return {"error": f"no job with id {job_id}"}
        if j.interviews:
            # Save to the most recent interview record.
            iv = sorted(j.interviews, key=lambda x: x.created_at, reverse=True)[0]
            iv.prep_notes = (prep_notes or "").strip()
            commit()
            return {"ok": True, "job_id": job_id, "interview_id": iv.id,
                    "message": f"Prep guide saved to interview record for {j.company}."}
        else:
            # No interview record yet — append to job notes.
            existing = (j.notes or "").rstrip()
            j.notes = (existing + "\n\n--- INTERVIEW PREP ---\n" + (prep_notes or "").strip()).lstrip()
            commit()
            return {"ok": True, "job_id": job_id, "interview_id": None,
                    "warning": "No interview record found — prep notes saved to job notes instead. "
                               "Add an interview debrief record when ready."}


@_ptool()
def get_weekly_summary() -> dict:
    """Return a summary of pipeline activity over the past 7 days for the Weekly Strategy Review.

    Includes: jobs added, status changes logged in job_notes, interviews completed,
    and any AIInsights created. Gives Claude the data it needs to write a coherent
    weekly review without having to parse the full pipeline manually.
    """
    from datetime import datetime as _dt, timedelta, timezone
    with flask_app.app_context():
        week_ago = _dt.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)

        new_jobs = Job.query.filter(Job.created_at >= week_ago).all()
        status_notes = (
            JobNote.query
            .filter(JobNote.note_type == "status_change")
            .filter(JobNote.created_at >= week_ago)
            .order_by(JobNote.created_at.desc())
            .all()
        )
        new_interviews = (
            db.session.query(Interview)
            .filter(Interview.created_at >= week_ago)
            .all()
        )
        recent_insights = (
            AIInsight.query
            .filter(AIInsight.created_at >= week_ago)
            .order_by(AIInsight.created_at.desc())
            .all()
        )

        return {
            "period_days": 7,
            "new_jobs_added": len(new_jobs),
            "new_jobs": [{"id": j.id, "title": j.title, "company": j.company,
                          "status": j.status, "source": j.source} for j in new_jobs],
            "status_changes": [
                {"job_id": n.job_id, "content": n.content,
                 "when": n.created_at.strftime("%Y-%m-%d")}
                for n in status_notes
            ],
            "interviews_completed": len(new_interviews),
            "interviews": [
                {"job_id": iv.job_id, "round": iv.round_type,
                 "self_rating": iv.self_rating,
                 "went_well": (iv.went_well or "")[:200],
                 "to_improve": (iv.to_improve or "")[:200]}
                for iv in new_interviews
            ],
            "insights_this_week": len(recent_insights),
        }


# ---------------------------------------------------------------------------
# OAuth 2.0 helpers
# ---------------------------------------------------------------------------

def _base_url() -> str:
    url = os.environ.get("PUBLIC_MCP_URL", "").rstrip("/")
    if not url:
        url = f"http://localhost:{_MCP_PORT}"
        _log.warning("PUBLIC_MCP_URL is not set — falling back to http://localhost:%d. Set this in production.", _MCP_PORT)
    return url


def _oauth_metadata() -> dict:
    base = _base_url()
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "revocation_endpoint_auth_methods_supported": ["none"],
    }


_AUTH_PAGE = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>JobSquire - Authorize Claude</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 400px; margin: 80px auto;
             padding: 0 1.25rem; color: #1a1a1a; }}
    h2 {{ margin-bottom: .25rem; }}
    p  {{ color: #555; margin-top: 0; }}
    .consent {{ background: #f3f1fc; border: 1px solid #d8d1f5; border-radius: 8px;
                padding: .8rem 1rem; margin-top: 1rem; }}
    .consent .client {{ font-weight: 700; font-size: 1.05rem; word-break: break-word; }}
    .consent .dest {{ color: #555; font-size: .85rem; margin-top: .3rem; word-break: break-all; }}
    .consent label {{ display: flex; align-items: flex-start; gap: .5rem; margin-top: .75rem;
                       font-weight: 400; font-size: .9rem; }}
    .consent input[type=checkbox] {{ margin-top: .2rem; }}
    label {{ display: block; margin: 1rem 0 .3rem; font-weight: 600; }}
    input[type=text], input[type=password] {{
      width: 100%; padding: .55rem .7rem; font-size: 1rem;
      border: 1px solid #ccc; border-radius: 6px; box-sizing: border-box;
    }}
    button {{
      margin-top: 1.4rem; width: 100%; padding: .7rem; font-size: 1rem; font-weight: 600;
      background: #6c4beb; color: #fff; border: none; border-radius: 6px; cursor: pointer;
    }}
    button:hover {{ background: #5a3dcc; }}
    .err {{ color: #c0392b; margin-top: .75rem; font-size: .95rem; }}
  </style>
</head>
<body>
  <h2>Connect Claude to JobSquire</h2>
  <p>Sign in with your JobSquire account to let the application below read and update your pipeline.</p>
  <div class="consent">
    <div class="client">{client_name}</div>
    <div class="dest">will redirect to: {redirect_host}</div>
  </div>
  <form method="post">
    <input type="hidden" name="client_id"             value="{client_id}">
    <input type="hidden" name="redirect_uri"          value="{redirect_uri}">
    <input type="hidden" name="state"                 value="{state}">
    <input type="hidden" name="code_challenge"        value="{code_challenge}">
    <input type="hidden" name="code_challenge_method" value="{code_challenge_method}">
    <label for="u">Username</label>
    <input id="u" type="text" name="username" autocomplete="username" autofocus>
    <label for="p">Password</label>
    <input id="p" type="password" name="password" autocomplete="current-password">
    <div class="consent">
      <label for="c">
        <input id="c" type="checkbox" name="consent" value="yes" required>
        <span>I want to let <strong>{client_name}</strong> access my JobSquire pipeline.</span>
      </label>
    </div>
    {error_html}
    <button type="submit">Authorize</button>
  </form>
</body>
</html>
"""


def _render_auth_page(*, client_id, redirect_uri, state, code_challenge,
                       code_challenge_method, error_html) -> str:
    """Render `_AUTH_PAGE` with every interpolated value HTML-escaped (SEC-01).

    `error_html` is the one field allowed to carry markup — it is always one
    of the fixed `<p class="err">…</p>` strings below, never derived from
    request input.
    """
    client_name = _clients.get(client_id, {}).get("client_name", "Unknown client")
    redirect_host = urlsplit(redirect_uri).netloc or redirect_uri
    return _AUTH_PAGE.format(
        client_id=html.escape(client_id, quote=True),
        redirect_uri=html.escape(redirect_uri, quote=True),
        state=html.escape(state, quote=True),
        code_challenge=html.escape(code_challenge, quote=True),
        code_challenge_method=html.escape(code_challenge_method, quote=True),
        client_name=html.escape(client_name, quote=True),
        redirect_host=html.escape(redirect_host, quote=True),
        error_html=error_html,
    )


# SEC-06: none of the /oauth/* POST handlers below capped how much of a
# request body _read_body would accumulate in memory. 64 KiB matches the
# SWAG client_max_body_size posture documented elsewhere for this surface and
# comfortably covers every legitimate payload here (DCR JSON, a login form,
# or a token/revoke form).
_MAX_OAUTH_BODY_BYTES = 64 * 1024


class _BodyTooLarge(Exception):
    """Raised by _read_body when a request body exceeds _MAX_OAUTH_BODY_BYTES."""


async def _read_body(receive, max_bytes: int = _MAX_OAUTH_BODY_BYTES) -> bytes:
    body = b""
    while True:
        ev = await receive()
        body += ev.get("body", b"")
        if len(body) > max_bytes:
            raise _BodyTooLarge()
        if not ev.get("more_body"):
            break
    return body


async def _read_body_or_413(receive, send):
    """``_read_body``, but on overflow send a 413 response and return ``None``.

    Callers must ``return`` immediately when this returns ``None`` — the
    response has already been sent.
    """
    try:
        return await _read_body(receive)
    except _BodyTooLarge:
        await _respond(send, 413, {"error": "payload_too_large"})
        return None


_SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"),
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
]


def _consent_headers(redirect_uri: str) -> list:
    """Security headers for the consent page, whose form ends in a redirect to the client.

    Browsers apply form-action to that redirect too, so 'self' alone silently
    blocks it and the page just sits there. Allows only the origin of the
    already-validated, registered redirect_uri.
    """
    parts = urlsplit(redirect_uri)
    if not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d+)?|\[[0-9A-Fa-f:]+\](:\d+)?", parts.netloc):
        return _SECURITY_HEADERS
    source = f"form-action 'self' {parts.scheme}://{parts.netloc}".encode()
    return [(name, value.replace(b"form-action 'self'", source)) for name, value in _SECURITY_HEADERS]


async def _respond(send, status: int, body, content_type: str = "application/json",
                   security_headers: list | None = None):
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    elif isinstance(body, str):
        body = body.encode()
    await send({
        "type": "http.response.start", "status": status,
        "headers": [
            (b"content-type", content_type.encode()),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
            *(security_headers or _SECURITY_HEADERS),
        ],
    })
    await send({"type": "http.response.body", "body": body})


def _parse_qs(scope) -> dict:
    raw = scope.get("query_string", b"").decode()
    return {k: v[0] for k, v in parse_qs(raw).items()}


async def _handle_oauth_metadata(scope, receive, send):
    await _respond(send, 200, _oauth_metadata())


async def _handle_revoke(scope, receive, send):
    """RFC 7009 token revocation endpoint.

    Accepts token= in the POST body. Always returns 200 per the spec — the
    caller shouldn't be able to probe whether a given token existed.
    """
    raw = await _read_body_or_413(receive, send)
    if raw is None:
        return
    params = {k: v[0] for k, v in parse_qs(raw.decode()).items()} if raw.strip() else {}
    token = params.get("token", "").strip()
    if token and token in _tokens:
        del _tokens[token]
        _save_tokens(_tokens)
    await _respond(send, 200, {})


def _valid_redirect_uri(uri) -> bool:
    """Absolute https:// URL, no fragment, sane length (SEC-01/SEC-02).

    Loopback http:// is allowed too, for local testing against a non-proxied
    MCP server — the same carve-out the deploy guard elsewhere in the app
    makes for http on loopback.
    """
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    parts = urlsplit(uri)
    if parts.fragment:
        return False
    if parts.scheme == "https" and parts.netloc:
        return True
    if parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"):
        return True
    return False


async def _handle_register(scope, receive, send):
    ip = _get_client_ip(scope)
    if not _register_rate_ok(ip):
        await _respond(send, 429, {"error": "too_many_requests"})
        return
    if len(_clients) >= _MAX_CLIENTS:
        await _respond(send, 503, {"error": "registration_temporarily_unavailable"})
        return
    raw = await _read_body_or_413(receive, send)
    if raw is None:
        return
    try:
        data = json.loads(raw)
    except Exception:
        await _respond(send, 400, {"error": "invalid_request"})
        return
    redirect_uris = data.get("redirect_uris", [])
    if not isinstance(redirect_uris, list) or not redirect_uris or \
            not all(_valid_redirect_uri(u) for u in redirect_uris):
        await _respond(send, 400, {
            "error": "invalid_redirect_uri",
            "error_description": "redirect_uris must be absolute https:// URLs with no fragment",
        })
        return
    _record_register_attempt(ip)
    client_id = secrets.token_urlsafe(16)
    # Capture client_name so it can be stored with issued tokens for the management UI.
    client_name = (data.get("client_name") or "").strip() or "Unknown client"
    _clients[client_id] = {
        "redirect_uris": redirect_uris,
        "client_name": client_name,
    }
    await _respond(send, 201, {
        "client_id": client_id,
        "client_name": client_name,
        "redirect_uris": redirect_uris,
    })


async def _handle_authorize_get(scope, receive, send):
    qs = _parse_qs(scope)
    client_id = qs.get("client_id", "")
    redirect_uri = qs.get("redirect_uri", "")
    registered = _clients.get(client_id, {}).get("redirect_uris", [])
    if not registered or redirect_uri not in registered:
        await _respond(send, 400,
                       "invalid_request: client_id unknown or redirect_uri not registered",
                       "text/plain")
        return
    code_challenge = qs.get("code_challenge", "")
    code_challenge_method = qs.get("code_challenge_method", "")
    if not code_challenge or code_challenge_method != "S256":
        await _respond(send, 400, "invalid_request: PKCE with S256 is required", "text/plain")
        return
    page = _render_auth_page(
        client_id=client_id,
        redirect_uri=redirect_uri,
        state=qs.get("state", ""),
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        error_html="",
    )
    await _respond(send, 200, page, "text/html; charset=utf-8",
                   _consent_headers(redirect_uri))


def _get_client_ip(scope: dict) -> str:
    """Return the real client IP, reading X-Real-IP when the direct
    connection comes from a private/loopback address (i.e. a reverse proxy).

    Trusts X-Real-IP set by nginx/SWAG (proxy_set_header X-Real-IP $remote_addr)
    only. X-Forwarded-For is deliberately NOT consulted (SEC-06): SWAG, this
    project's documented reverse-proxy topology, always sets X-Real-IP, so the
    XFF fallback was unnecessary attack surface -- a proxy that *appends*
    rather than *replaces* X-Forwarded-For (or a request that reaches this app
    directly, bypassing the proxy, from an internal-looking address) would let
    a client spoof the rate-limit key that header feeds. Only acts on headers
    when the TCP peer is in a private range -- public-IP direct connections are
    used as-is so a malicious client cannot spoof its address by injecting
    headers.
    """
    direct_ip = scope.get("client", ("unknown", 0))[0]
    _PRIVATE_PREFIXES = ("10.", "172.", "192.168.", "127.", "::1", "fc", "fd")
    if any(direct_ip.startswith(p) for p in _PRIVATE_PREFIXES):
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        real_ip = headers.get(b"x-real-ip", b"").decode().strip()
        if real_ip:
            return real_ip
    return direct_ip


async def _handle_authorize_post(scope, receive, send):
    raw = await _read_body_or_413(receive, send)
    if raw is None:
        return
    params = {k: v[0] for k, v in parse_qs(raw.decode()).items()}

    username = params.get("username", "").strip()
    password = params.get("password", "")
    client_id = params.get("client_id", "")
    redirect_uri = params.get("redirect_uri", "")
    state = params.get("state", "")
    code_challenge = params.get("code_challenge", "")
    code_challenge_method = params.get("code_challenge_method", "")

    ip = _get_client_ip(scope)
    if not _login_rate_ok(ip):
        await _respond(send, 429, "Too many failed login attempts. Try again later.", "text/plain")
        return

    registered = _clients.get(client_id, {}).get("redirect_uris", [])
    if not registered or redirect_uri not in registered:
        await _respond(send, 400,
                       "invalid_request: client_id unknown or redirect_uri not registered",
                       "text/plain")
        return
    if not code_challenge or code_challenge_method != "S256":
        await _respond(send, 400, "invalid_request: PKCE with S256 is required", "text/plain")
        return

    # Validate against Job Squire DB. Any valid account (admin or user) may
    # authorize an MCP client — this is intentional for this two-user app.
    authed = False
    with flask_app.app_context():
        from .models import User
        user = User.query.filter_by(username=username).first()
        password_hash = user.password_hash if user else _DUMMY_PASSWORD_HASH
        password_ok = check_password_hash(password_hash, password)
        if user and password_ok:
            authed = True

    if not authed:
        _record_login_failure(ip)
        page = _render_auth_page(
            client_id=client_id, redirect_uri=redirect_uri, state=state,
            code_challenge=code_challenge, code_challenge_method=code_challenge_method,
            error_html='<p class="err">Incorrect username or password.</p>',
        )
        await _respond(send, 200, page, "text/html; charset=utf-8",
                       _consent_headers(redirect_uri))
        return

    _login_failures.pop(ip, None)
    code = secrets.token_urlsafe(32)
    _codes[code] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        "exp": time.time() + 600,
    }
    sep = "&" if "?" in redirect_uri else "?"
    location = f"{redirect_uri}{sep}code={code}&state={state}"
    await send({
        "type": "http.response.start", "status": 302,
        "headers": [
            (b"location", location.encode()),
            (b"cache-control", b"no-store"),
            *_SECURITY_HEADERS,
        ],
    })
    await send({"type": "http.response.body", "body": b""})


async def _handle_token(scope, receive, send):
    # Claude.ai may send token params in the query string rather than the body.
    # Merge both; body takes precedence so form submissions still win.
    qs_params = _parse_qs(scope)
    raw = await _read_body_or_413(receive, send)
    if raw is None:
        return
    body_params = {k: v[0] for k, v in parse_qs(raw.decode()).items()} if raw.strip() else {}
    params = {**qs_params, **body_params}

    code = params.get("code", "")
    code_verifier = params.get("code_verifier", "")

    rec = _codes.pop(code, None)
    if not rec or rec["exp"] < time.time():
        await _respond(send, 400, {"error": "invalid_grant",
                                   "error_description": "code expired or not found"})
        return

    # PKCE verification (S256) — always required. /authorize refuses to issue a
    # code without an S256 challenge, so a record lacking one is rejected here too.
    expected_challenge = rec.get("code_challenge")
    digest = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()
    if not expected_challenge or digest != expected_challenge:
        await _respond(send, 400, {"error": "invalid_grant",
                                   "error_description": "PKCE verification failed"})
        return

    client_id = rec["client_id"]
    client_name = _clients.get(client_id, {}).get("client_name", "Unknown client")
    now = time.time()

    # Revoke any prior tokens for this client so re-auth doesn't accumulate stale entries.
    stale = [k for k, v in _tokens.items() if v.get("client_id") == client_id]
    for k in stale:
        del _tokens[k]

    token = secrets.token_urlsafe(48)
    _tokens[token] = {
        "client_id": client_id,
        "client_name": client_name,
        "issued_at": now,
        "exp": now + _TOKEN_TTL,
    }
    _save_tokens(_tokens)
    await _respond(send, 200, {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": _TOKEN_TTL,
    })


def _extract_bearer(scope) -> str:
    for name, val in scope.get("headers", []):
        if name.lower() == b"authorization":
            v = val.decode()
            if v.lower().startswith("bearer "):
                return v[7:].strip()
    return ""


# ---------------------------------------------------------------------------
# Main ASGI app
# ---------------------------------------------------------------------------

# stateless_http and transport_security moved here from the MCPServer
# constructor in mcp 2.x (see the comment where `mcp` is constructed above).
_inner = mcp.streamable_http_app(stateless_http=True, transport_security=_transport_security)


async def _send_json(send, status, body):
    data = json.dumps(body).encode()
    await send({
        "type": "http.response.start", "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(data)).encode()),
            *_SECURITY_HEADERS,
        ],
    })
    await send({"type": "http.response.body", "body": data})


def _scope_for_inner(scope: dict, path: str) -> dict:
    """Rewrite the request path before handing off to FastMCP's _inner app."""
    return {**scope, "path": path, "raw_path": path.encode()}


async def asgi_app(scope, receive, send):
    if scope["type"] != "http":
        await _inner(scope, receive, send)
        return

    path = scope.get("path", "")
    method = scope.get("method", "GET").upper()

    # Health check — always open
    if path == "/health":
        await _send_json(send, 200, {"ok": True})
        return

    # SEC-03: the Settings "MCP Connector" toggle must actually gate this
    # surface. Everything below (metadata, register/authorize/token/revoke,
    # and /mcp itself — both the OAuth and static-key auth paths) is closed
    # with a 404 while AIConfig.mcp_enabled is off, so disabling the toggle
    # really does take the connector off the internet.
    with flask_app.app_context():
        _mcp_cfg = db.session.get(AIConfig, 1)
    if not _mcp_cfg or not _mcp_cfg.mcp_enabled:
        await _send_json(send, 404, {"error": "not_found"})
        return

    # RFC 9396 Protected Resource Metadata — Claude probes this before falling
    # back to oauth-authorization-server.  Return enough to point it at our AS.
    if path in ("/.well-known/oauth-protected-resource",) or \
            path.startswith("/.well-known/oauth-protected-resource/"):
        base = _base_url()
        await _respond(send, 200, {"resource": base, "authorization_servers": [base]})
        return

    # OAuth Authorization Server Metadata (RFC 8414)
    if path == "/.well-known/oauth-authorization-server":
        await _handle_oauth_metadata(scope, receive, send)
        return

    # OAuth Dynamic Client Registration
    # Claude.ai strips the path prefix from registration_endpoint, so we handle both.
    if path in ("/oauth/register", "/register") and method == "POST":
        await _handle_register(scope, receive, send)
        return

    # OAuth Authorization endpoint
    # Claude.ai ignores authorization_endpoint from metadata and appends /authorize to the
    # server base URL, so we handle both /oauth/authorize and /authorize.
    if path in ("/oauth/authorize", "/authorize"):
        if method == "GET":
            await _handle_authorize_get(scope, receive, send)
        else:
            await _handle_authorize_post(scope, receive, send)
        return

    # OAuth Token endpoint
    # Same issue — Claude.ai appends /token to base URL instead of using token_endpoint.
    if path in ("/oauth/token", "/token") and method == "POST":
        await _handle_token(scope, receive, send)
        return

    # OAuth Revocation endpoint (RFC 7009)
    if path in ("/oauth/revoke", "/revoke") and method == "POST":
        await _handle_revoke(scope, receive, send)
        return

    # MCP endpoint — accept OAuth Bearer token OR static API key
    bearer = _extract_bearer(scope)

    # Static API key auth — see app/mcp_auth.py for the full spec (shape,
    # constant-time compare, TTL, and the loopback-only reachability rule).
    # Intended for scripts and non-Claude tools that can't do OAuth.
    with flask_app.app_context():
        from datetime import datetime as _dt, timezone as _tz
        cfg = db.session.get(AIConfig, 1)
        if cfg and verify_static_token(
            bearer, cfg.mcp_api_key_enc, flask_app.config["SECRET_KEY"],
            flask_app.config.get("DEPLOY_MODE"), cfg.mcp_api_key_allow_network,
            expires_at=cfg.mcp_api_key_expires_at,
        ):
            if _should_write_last_used():
                cfg.mcp_api_key_last_used_at = _dt.now(_tz.utc)
                commit()
            await _inner(_scope_for_inner(scope, "/mcp"), receive, send)
            return

    # OAuth Bearer token (issued by /oauth/token above).
    # Reload from disk (at most every _TOKENS_CACHE_TTL seconds -- see
    # _refresh_tokens_cache) so that revocations made by the main-app web
    # process (which edits oauth_tokens.json directly) take effect without
    # requiring an MCP server restart.
    _refresh_tokens_cache()
    matched_token = _match_bearer_token(bearer)
    if matched_token and _tokens[matched_token]["exp"] > time.time():
        await _inner(_scope_for_inner(scope, "/mcp"), receive, send)
        return

    await _send_json(send, 401, {"error": "unauthorized"})


def main():
    port = int(os.environ.get("MCP_PORT", "9000"))
    uvicorn.run(asgi_app, host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()
