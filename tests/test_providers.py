# Copyright (C) 2026 D. Brandmeyer
# Licensed under the GNU Affero General Public License v3 or later.
"""Tests for the job-board provider adapters (``app/providers.py``) and the
search orchestration helpers (``app/search.py``).

All HTTP is mocked — no test makes a live network call. Adapters are exercised
by monkeypatching ``providers._request`` (the single choke point every
``search_*`` function calls) with a fake response, then asserting the adapter
yields normalized job dicts with the expected fields.

Search-orchestration coverage focuses on the pieces with real logic: in-batch
and DB-level dedup in ``ingest_jobs``, the per-provider cooldown after a 503,
and the daily run-count bookkeeping. The cooldown/daily-run files are redirected
to a temp path so nothing touches a shared DATA_DIR.
"""
import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

import app.providers as providers


# A complete search config as the orchestration would build it.
CFG = {
    "location": "Las Vegas, NV",
    "radius_miles": 25,
    "results_per_query": 25,
    "max_age_days": 14,
    "min_salary": None,
}


class FakeResp:
    """Minimal stand-in for a requests.Response."""

    def __init__(self, json_data=None, text=""):
        self._json = json_data
        self.text = text

    def json(self):
        return self._json

    def raise_for_status(self):
        return None


def _patch_request(monkeypatch, resp):
    """Make every provider HTTP call return ``resp`` regardless of args."""
    monkeypatch.setattr(providers, "_request", lambda *a, **k: resp)


# ---------------------------------------------------------------------------
# 1. Per-provider response parsing
# ---------------------------------------------------------------------------

PROVIDER_CASES = {
    "adzuna": (
        {"app_id": "a", "app_key": "b"},
        FakeResp(json_data={"results": [{
            "id": 111, "title": "Platform Engineer",
            "company": {"display_name": "Acme"},
            "location": {"display_name": "Las Vegas, NV"},
            "redirect_url": "https://adzuna.example/1",
            "salary_min": 100000, "salary_max": 120000,
            "description": "<p>Build platforms</p>",
            "created": "2026-06-01T00:00:00Z",
        }]}),
        {"external_id": "111", "source": "adzuna", "title": "Platform Engineer",
         "company": "Acme", "url": "https://adzuna.example/1",
         "salary": "$100,000 - $120,000", "description": "Build platforms",
         "date_posted": "2026-06-01"},
    ),
    "jooble": (
        {"key": "k"},
        FakeResp(json_data={"jobs": [{
            "id": 222, "title": "Backend Developer", "company": "Beta LLC",
            "location": "Las Vegas, NV", "link": "https://jooble.example/2",
            "salary": "$90k", "snippet": "Do backend work",
            "updated": "2026-06-02",
        }]}),
        {"external_id": "222", "source": "jooble", "title": "Backend Developer",
         "company": "Beta LLC", "url": "https://jooble.example/2",
         "salary": "$90k", "date_posted": "2026-06-02"},
    ),
    "usajobs": (
        {"email": "seeker@example.com", "api_key": "k"},
        FakeResp(json_data={"SearchResult": {"SearchResultItems": [{
            "MatchedObjectDescriptor": {
                "PositionID": "PD-9", "PositionTitle": "IT Specialist",
                "OrganizationName": "Dept of Example",
                "PositionLocationDisplay": "Las Vegas, NV",
                "PositionURI": "https://usajobs.example/9",
                "PositionRemuneration": [
                    {"MinimumRange": "80000", "MaximumRange": "100000"}],
                "QualificationSummary": "Federal IT role",
                "PublicationStartDate": "2026-05-15",
            }}]}}),
        {"external_id": "PD-9", "source": "usajobs", "title": "IT Specialist",
         "company": "Dept of Example", "url": "https://usajobs.example/9",
         "salary": "$80,000 - $100,000", "date_posted": "2026-05-15"},
    ),
    "googlejobs": (
        {"api_key": "k"},
        FakeResp(json_data={"jobs_results": [{
            "job_id": "g-42", "title": "DevOps Engineer",
            "company_name": "Goog Aggregate", "location": "Las Vegas, NV",
            "apply_options": [{"link": "https://apply.example/42"}],
            "description": "Cloud work",
            "detected_extensions": {"posted_at": "2 days ago"},
        }], "serpapi_pagination": {}}),
        {"external_id": "g-42", "source": "googlejobs", "title": "DevOps Engineer",
         "company": "Goog Aggregate", "url": "https://apply.example/42"},
    ),
    "himalayas": (
        {},
        FakeResp(json_data={"jobs": [{
            "guid": "https://himalayas.app/j/1", "title": "Engineer", "companyName": "Hima Co",
            "applicationLink": "https://himalayas.app/apply/1", "minSalary": 30, "maxSalary": 40,
            "salaryPeriod": "hourly", "currency": None, "locationRestrictions": ["United States"],
            "description": "<p>Work</p>", "pubDate": None,
        }]}),
        {"external_id": "https://himalayas.app/j/1", "source": "himalayas",
         "company": "Hima Co", "url": "https://himalayas.app/apply/1",
         "location": "Remote (United States)", "salary": "$30 - $40 (hourly)"},
    ),
    "jsearch": (
        {"api_key": "k"},
        FakeResp(json_data={"data": {"jobs": [{
            "job_id": "js-1", "job_title": "Engineer", "employer_name": "JS Co",
            "job_city": "Las Vegas", "job_state": "NV", "job_apply_link": "https://js.example/1",
            "job_min_salary": 80000, "job_max_salary": 90000, "job_salary_period": "YEAR",
            "job_posted_at_datetime_utc": "2026-06-04T00:00:00.000Z",
        }]}}),
        {"external_id": "js-1", "source": "jsearch", "company": "JS Co",
         "location": "Las Vegas, NV", "salary": "$80,000 - $90,000", "date_posted": "2026-06-04"},
    ),
    "jobicy": (
        {},
        FakeResp(json_data={"jobs": [{
            "id": "jb-7", "jobTitle": "Remote Python Engineer",
            "companyName": "Jobicy Co", "url": "https://jobicy.example/7",
            "salaryMin": 95000, "salaryMax": 115000,
            "salaryCurrency": "USD", "salaryPeriod": "yearly",
            "jobExcerpt": "Remote python", "pubDate": "2026-06-04",
        }]}),
        {"external_id": "jb-7", "source": "jobicy",
         "title": "Remote Python Engineer", "company": "Jobicy Co",
         "url": "https://jobicy.example/7", "location": "Remote",
         "salary": "$95,000 - $115,000", "date_posted": "2026-06-04"},
    ),
}


@pytest.mark.parametrize("provider", list(PROVIDER_CASES))
def test_provider_parses_response(provider, monkeypatch):
    creds, resp, expected = PROVIDER_CASES[provider]
    _patch_request(monkeypatch, resp)

    results, err = providers.search_provider(provider, creds, ["engineer"], CFG)

    assert err is None
    assert len(results) == 1
    job = results[0]
    for key, value in expected.items():
        assert job[key] == value, f"{provider}: {key} = {job[key]!r}, expected {value!r}"
    # Every adapter must emit the full normalized shape.
    for field in ("external_id", "source", "title", "company", "location",
                  "url", "salary", "description", "date_posted"):
        assert field in job


def test_themuse_filters_by_title(monkeypatch):
    """The Muse has no keyword param, so titles are filtered client-side."""
    resp = FakeResp(json_data={"results": [
        {"id": 1, "name": "Senior Platform Engineer",
         "company": {"name": "Muse Co"}, "locations": [{"name": "Las Vegas, NV"}],
         "refs": {"landing_page": "https://muse.example/1"},
         "contents": "Engineer role", "publication_date": "2026-06-05"},
        {"id": 2, "name": "Marketing Manager",
         "company": {"name": "Muse Co"}, "locations": [{"name": "Las Vegas, NV"}],
         "refs": {"landing_page": "https://muse.example/2"},
         "contents": "Marketing role", "publication_date": "2026-06-05"},
    ], "page_count": 1})
    _patch_request(monkeypatch, resp)

    results, err = providers.search_provider("themuse", {}, ["engineer"], CFG)

    assert err is None
    # Only the title containing "engineer" survives the client-side filter.
    assert [j["title"] for j in results] == ["Senior Platform Engineer"]
    assert results[0]["external_id"] == "1"
    assert results[0]["source"] == "themuse"


# ---------------------------------------------------------------------------
# 2. Missing-credential handling
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider,creds", [
    ("adzuna", {}),
    ("adzuna", {"app_id": "only-id"}),          # app_key still missing
    ("jooble", {}),
    ("usajobs", {"email": "e@x.com"}),          # api_key missing
    ("googlejobs", {}),
])
def test_missing_credentials_skips_provider(provider, creds, monkeypatch):
    # If a network call were made this would raise, proving none happens.
    def explode(*a, **k):
        raise AssertionError("no HTTP call should be made when creds are missing")
    monkeypatch.setattr(providers, "_request", explode)

    results, err = providers.search_provider(provider, creds, ["engineer"], CFG)

    assert results == []
    assert err is not None
    assert "missing credential" in err


def test_keyless_providers_need_no_credentials(monkeypatch):
    """jobicy declares no required fields, so empty creds are fine."""
    _patch_request(monkeypatch, FakeResp(json_data={"jobs": []}))
    for provider in ("jobicy",):
        results, err = providers.search_provider(provider, {}, ["engineer"], CFG)
        assert err is None
        assert results == []


def test_unknown_provider_returns_error(monkeypatch):
    results, err = providers.search_provider("notaprovider", {}, ["x"], CFG)
    assert results == []
    assert "unknown provider" in err


# ---------------------------------------------------------------------------
# International location support: cfg["country"] drives Adzuna's URL path and
# Google Jobs' "gl" param; an Adzuna-unsupported country is rejected up front
# (no HTTP call) rather than left to fail against the API on every run.
# ---------------------------------------------------------------------------

def test_cfg_without_country_defaults_to_us(monkeypatch):
    """Backward compatibility: existing cfg dicts (no 'country' key) behave as US."""
    captured = {}

    def fake_request(method, url, **kwargs):
        captured["url"] = url
        return FakeResp(json_data={"results": []})
    monkeypatch.setattr(providers, "_request", fake_request)

    results, err = providers.search_provider(
        "adzuna", {"app_id": "a", "app_key": "b"}, ["engineer"], CFG)

    assert err is None
    assert captured["url"] == "https://api.adzuna.com/v1/api/jobs/us/search/1"


@pytest.mark.parametrize("country,path", [
    ("GB", "gb"), ("gb", "gb"), ("DE", "de"), ("US", "us"),
])
def test_adzuna_uses_configured_country_in_url(monkeypatch, country, path):
    captured = {}

    def fake_request(method, url, **kwargs):
        captured["url"] = url
        return FakeResp(json_data={"results": []})
    monkeypatch.setattr(providers, "_request", fake_request)

    cfg = dict(CFG, country=country)
    results, err = providers.search_provider(
        "adzuna", {"app_id": "a", "app_key": "b"}, ["engineer"], cfg)

    assert err is None
    assert captured["url"] == f"https://api.adzuna.com/v1/api/jobs/{path}/search/1"


def test_adzuna_rejects_unsupported_country_without_http_call(monkeypatch):
    def explode(*a, **k):
        raise AssertionError("no HTTP call should be made for an unsupported country")
    monkeypatch.setattr(providers, "_request", explode)

    cfg = dict(CFG, country="JP")  # Japan is not in ADZUNA_COUNTRIES
    results, err = providers.search_provider(
        "adzuna", {"app_id": "a", "app_key": "b"}, ["engineer"], cfg)

    assert results == []
    assert "JP" in err
    assert "not one of the countries" in err


def test_googlejobs_gl_param_follows_configured_country(monkeypatch):
    captured = {}

    def fake_request(method, url, **kwargs):
        captured["params"] = kwargs.get("params", {})
        return FakeResp(json_data={"jobs_results": [], "serpapi_pagination": {}})
    monkeypatch.setattr(providers, "_request", fake_request)

    cfg = dict(CFG, country="DE")
    results, err = providers.search_provider(
        "googlejobs", {"api_key": "k"}, ["engineer"], cfg)

    assert err is None
    assert captured["params"]["gl"] == "de"


# ---------------------------------------------------------------------------
# 3. HTTP errors are surfaced (503 is the cooldown trigger in search.py)
# ---------------------------------------------------------------------------

def _http_error(status_code):
    resp = requests.models.Response()
    resp.status_code = status_code
    resp._content = b""
    return requests.HTTPError(response=resp)


def test_503_surfaces_as_error(monkeypatch):
    def boom(*a, **k):
        raise _http_error(503)
    monkeypatch.setattr(providers, "_request", boom)

    results, err = providers.search_provider(
        "adzuna", {"app_id": "a", "app_key": "b"}, ["engineer"], CFG)

    assert results == []
    # search.py keys cooldown off the substring "503" (or "service unavailable").
    assert "503" in err


def test_401_surfaces_as_error(monkeypatch):
    def boom(*a, **k):
        raise _http_error(401)
    monkeypatch.setattr(providers, "_request", boom)

    results, err = providers.search_provider(
        "googlejobs", {"api_key": "bad"}, ["engineer"], CFG)

    assert results == []
    assert "401" in err


def test_one_provider_error_does_not_raise(monkeypatch):
    """A provider raising an unexpected error is caught, not propagated."""
    def boom(*a, **k):
        raise ValueError("kaboom")
    monkeypatch.setattr(providers, "_request", boom)

    results, err = providers.search_provider(
        "adzuna", {"app_id": "a", "app_key": "b"}, ["engineer"], CFG)

    assert results == []
    assert err is not None


# ---------------------------------------------------------------------------
# 4. Dedup in ingest_jobs (needs an app context for the DB)
# ---------------------------------------------------------------------------

def test_ingest_dedup_within_batch(app_context):
    from app.search import ingest_jobs
    items = [
        {"title": "Dev", "company": "AcmeBatch", "source": "adzuna", "external_id": "1"},
        {"title": "Dev", "company": "AcmeBatch", "source": "adzuna", "external_id": "1"},
    ]
    created, skipped = ingest_jobs(items)
    assert len(created) == 1
    assert skipped == 1


def test_ingest_dedup_across_runs(app_context):
    from app.search import ingest_jobs
    items = [{"title": "Eng", "company": "BetaRuns", "source": "jooble",
              "external_id": "9"}]
    created_first, skipped_first = ingest_jobs(items)
    assert len(created_first) == 1
    assert skipped_first == 0

    created_second, skipped_second = ingest_jobs(items)
    assert len(created_second) == 0
    assert skipped_second == 1


def test_ingest_dedup_company_title_without_external_id(app_context):
    from app.search import ingest_jobs
    items = [
        {"title": "QA Analyst", "company": "GammaCT", "source": "adzuna"},
        # Same company/title, different casing, no external_id -> normalized dup.
        {"title": "qa analyst", "company": "gammact", "source": "adzuna"},
    ]
    created, skipped = ingest_jobs(items)
    assert len(created) == 1
    assert skipped == 1


def test_ingest_skips_incomplete_rows(app_context):
    from app.search import ingest_jobs
    items = [
        {"title": "", "company": "NoTitle", "source": "adzuna"},
        {"title": "NoCompany", "company": "", "source": "adzuna"},
    ]
    created, skipped = ingest_jobs(items)
    assert created == []
    assert skipped == 2


# ---------------------------------------------------------------------------
# REL-03: uq_jobs_source_external_id (DB-level guard behind ingest_jobs()'s
# read-then-insert dedupe check)
# ---------------------------------------------------------------------------

def test_ingest_stores_null_not_empty_string_for_missing_external_id(app_context):
    """A job with no external_id must land as NULL, not '' -- otherwise every
    no-external_id job from the same source would collide under the unique
    constraint (SQL NULL != NULL, but '' == '')."""
    from app.search import ingest_jobs
    created, skipped = ingest_jobs(
        [{"title": "Analyst", "company": "NullIdCo", "source": "referral"}]
    )
    assert len(created) == 1
    assert created[0].external_id is None


def test_ingest_multiple_no_external_id_jobs_same_source_do_not_collide(app_context):
    """Two distinct jobs from the same source, neither with an external_id, must
    both be created -- NULL external_id must not make them look like duplicates
    under uq_jobs_source_external_id."""
    from app.search import ingest_jobs
    created, skipped = ingest_jobs([
        {"title": "Analyst One", "company": "NullCollideCoA", "source": "referral"},
        {"title": "Analyst Two", "company": "NullCollideCoB", "source": "referral"},
    ])
    assert len(created) == 2
    assert skipped == 0


def test_db_unique_constraint_rejects_duplicate_source_external_id(app_context):
    """The constraint itself (not ingest_jobs()'s own check) rejects a second row
    with the same (source, external_id) -- this is the authoritative guard the
    race-condition fix in ingest_jobs() relies on."""
    from sqlalchemy.exc import IntegrityError

    from app.extensions import db
    from app.models import Job

    db.session.add(Job(company="ConstraintCo", title="Engineer",
                        source="jooble", external_id="uq-1", status="Saved"))
    db.session.commit()

    db.session.add(Job(company="ConstraintCoDup", title="Different Title",
                        source="jooble", external_id="uq-1", status="Saved"))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_ingest_race_integrity_error_treated_as_duplicate(app_context, monkeypatch):
    """Simulate the actual race REL-03 is about: a second process (e.g. MCP's
    add_jobs, per app/mcp_server.py) commits a row with the same (source,
    external_id) via a separate DB connection in the window between
    ingest_jobs()'s own read-check (which finds nothing) and its insert. The
    UNIQUE constraint must catch what the read-then-insert check missed, and
    ingest_jobs() must treat that as a normal skipped-duplicate, not a crash.
    """
    import sqlite3

    from app.extensions import db
    from app.models import Job
    from app.search import ingest_jobs

    db_path = app_context.config["SQLALCHEMY_DATABASE_URI"].replace("sqlite:///", "")
    real_add = db.session.add
    fired = {"done": False}

    def racy_add(instance, *args, **kwargs):
        # Fire once, right as ingest_jobs() stages its own new Job for this
        # (source, external_id) -- i.e. strictly after its read-then-check
        # dedupe already ran and found nothing, and strictly before its own
        # flush opens a write transaction (which would otherwise make this
        # second, independent connection block on SQLite's single-writer lock
        # instead of modelling two genuinely separate, non-overlapping commits).
        if (not fired["done"] and isinstance(instance, Job)
                and instance.source == "racezone" and instance.external_id == "race-1"):
            fired["done"] = True
            conn = sqlite3.connect(db_path, timeout=30)
            try:
                conn.execute(
                    "INSERT INTO jobs (company, title, source, external_id, status) "
                    "VALUES (?, ?, ?, ?, 'Saved')",
                    ("RaceWinner Co", "Race Winner Title", "racezone", "race-1"),
                )
                conn.commit()
            finally:
                conn.close()
        return real_add(instance, *args, **kwargs)

    monkeypatch.setattr(db.session, "add", racy_add)

    created, skipped = ingest_jobs([
        {"title": "Race Loser Title", "company": "RaceLoser Co",
         "source": "racezone", "external_id": "race-1"},
    ])

    assert created == []
    assert skipped == 1

    rows = Job.query.filter_by(source="racezone", external_id="race-1").all()
    assert len(rows) == 1
    assert rows[0].company == "RaceWinner Co"


def test_ingest_drops_non_http_url_scheme(app_context):
    """SEC-04: a javascript: (or other non-http(s)) URL must not be stored —
    templates render job.url straight into an <a href>."""
    from app.search import ingest_jobs
    items = [{"title": "Dev", "company": "EvilCo", "source": "adzuna",
              "url": "javascript:alert(document.cookie)"}]
    created, skipped = ingest_jobs(items)
    assert len(created) == 1
    assert created[0].url == ""


def test_ingest_keeps_http_and_https_url(app_context):
    from app.search import ingest_jobs
    items = [{"title": "Dev", "company": "GoodCo", "source": "adzuna",
              "url": "https://example.com/job/123"}]
    created, skipped = ingest_jobs(items)
    assert created[0].url == "https://example.com/job/123"


# ---------------------------------------------------------------------------
# 5. Cooldown + daily-run bookkeeping in search.py
# ---------------------------------------------------------------------------

@pytest.fixture
def search_mod(tmp_path, monkeypatch):
    """Isolate the cooldown / daily-run JSON files to a temp path."""
    from app import search
    monkeypatch.setattr(search, "_COOLDOWN_FILE", tmp_path / "cooldowns.json")
    monkeypatch.setattr(search, "_DAILY_RUNS_FILE", tmp_path / "daily_runs.json")
    return search


def test_cooldown_set_active_and_persisted(search_mod):
    cooldowns = search_mod._load_cooldowns()
    assert cooldowns == {}

    search_mod._set_cooldown(cooldowns, "adzuna")
    assert search_mod._in_cooldown(cooldowns, "adzuna") is True

    # Survives a save/load round trip.
    search_mod._save_cooldowns(cooldowns)
    reloaded = search_mod._load_cooldowns()
    assert search_mod._in_cooldown(reloaded, "adzuna") is True


def test_cooldown_lapses(search_mod):
    past = (datetime.now(timezone.utc).replace(tzinfo=None)
            - timedelta(hours=1)).isoformat(timespec="seconds")
    cooldowns = {"jooble": past}
    # Past timestamp -> no longer in cooldown; unknown provider -> never in cooldown.
    assert search_mod._in_cooldown(cooldowns, "jooble") is False
    assert search_mod._in_cooldown(cooldowns, "usajobs") is False


def test_daily_run_counts(search_mod):
    counts = {}
    assert search_mod._provider_runs_today(counts, "googlejobs") == 0

    search_mod._increment_provider_runs(counts, "googlejobs")
    assert search_mod._provider_runs_today(counts, "googlejobs") == 1

    search_mod._increment_provider_runs(counts, "googlejobs")
    assert search_mod._provider_runs_today(counts, "googlejobs") == 2

    # A stale entry from a previous day reads as zero for today.
    counts["adzuna"] = {"date": "2000-01-01", "count": 5}
    assert search_mod._provider_runs_today(counts, "adzuna") == 0


@pytest.mark.parametrize("miles,expected", [
    (1, "4"), (5, "8"), (10, "16"), (25, "40"), (50, "80"), (200, "80"),
])
def test_jooble_radius_is_converted_to_an_allowed_km_value(miles, expected):
    assert providers._jooble_radius(miles) == expected


def test_adzuna_distance_is_sent_in_km(monkeypatch):
    seen = {}

    def fake(method, url, **kwargs):
        seen.update(kwargs["params"])
        return FakeResp(json_data={"results": []})

    monkeypatch.setattr(providers, "_request", fake)
    providers.search_adzuna({}, "engineer", {**CFG, "radius_miles": 25})
    assert seen["distance"] == 40


@pytest.mark.parametrize("job,expected", [
    ({"salaryMin": 90000, "salaryMax": 135000}, "$90,000 - $135,000"),
    ({"salaryMin": 30, "salaryMax": 40, "salaryPeriod": "hourly"}, "$30 - $40 (hourly)"),
    ({"salaryMin": 50000, "salaryCurrency": "EUR"}, "EUR 50,000"),
    ({}, ""),
])
def test_jobicy_salary_formatting(job, expected):
    assert providers._jobicy_salary(job) == expected


def test_himalayas_skips_old_and_expired(monkeypatch):
    now = int(__import__("time").time())
    jobs = [{"guid": g, "title": "t", "companyName": "c", "pubDate": p, "expiryDate": e}
            for g, p, e in (("new", now, now + 999), ("old", now - 90 * 86400, None),
                            ("expired", now, now - 10))]
    _patch_request(monkeypatch, FakeResp(json_data={"jobs": jobs}))
    assert [j["external_id"] for j in providers.search_himalayas({}, "t", CFG)] == ["new"]


# ---------------------------------------------------------------------------
# Part-time jobs must not be hidden or downgraded
# ---------------------------------------------------------------------------

def test_ingest_keeps_same_title_in_a_different_city(app_context):
    from app.search import ingest_jobs
    created, skipped = ingest_jobs([
        {"title": "Barista", "company": "PlaceCo", "location": "Mesa, AZ", "source": "adzuna"},
        {"title": "Barista", "company": "PlaceCo", "location": "Tempe, AZ", "source": "adzuna"},
    ])
    assert (len(created), skipped) == (2, 0)


def test_ingest_merges_same_city_spelled_differently_or_blank(app_context):
    from app.search import ingest_jobs
    base = {"title": "Cashier", "company": "SpellCo", "source": "adzuna"}
    created, skipped = ingest_jobs([
        {**base, "location": "Mesa, AZ", "external_id": "a"},
        {**base, "location": "Mesa, Maricopa County", "external_id": "b"},
        {**base, "location": "", "external_id": "c"},
    ])
    assert (len(created), skipped) == (1, 2)


@pytest.mark.parametrize("rem, expected", [
    ({"MinimumRange": "22.50", "MaximumRange": "25", "RateIntervalCode": "PH"},
     "$22.50 - $25 (per hour)"),
    ({"MinimumRange": "50000", "MaximumRange": "60000", "RateIntervalCode": "PA"},
     "$50,000 - $60,000"),
    ({"MinimumRange": "20", "RateIntervalCode": "PH", "Description": "Per Hour"},
     "$20 (per hour)"),
])
def test_usajobs_salary_keeps_the_pay_period(rem, expected):
    from app.providers import _salary_text, _usajobs_period
    assert _salary_text(rem.get("MinimumRange"), rem.get("MaximumRange"),
                        period=_usajobs_period(rem)) == expected


def test_place_key_is_fast_on_hostile_locations():
    from app.search import _place
    assert _place("Remote (US)") == "remote"
    start = time.perf_counter()
    _place("(" * 100_000)
    assert time.perf_counter() - start < 1
