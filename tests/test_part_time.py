"""Part-time as a search option."""
import pytest

from app.employment import conflicts, employment_type, preference_text
from tests.conftest import login_admin


@pytest.mark.parametrize("raw, title, expected", [
    ("part_time", "", "Part-time"),
    ("PARTTIME", "", "Part-time"),
    (["Full-Time"], "", "Full-time"),
    ("Full Time", "", "Full-time"),
    (["Full-time", "Part-time"], "", "Unknown"),
    ("Contractor", "", "Contract"),
    (None, "Ramp Agent (Part Time)", "Part-time"),
    (None, "Part-time or full-time cashier", "Unknown"),
    (None, "Analyst", "Unknown"),
])
def test_employment_type(raw, title, expected):
    assert employment_type(raw, title) == expected


def test_only_a_stated_opposite_schedule_conflicts():
    assert conflicts("part", "Full-time") and conflicts("full", "Part-time")
    assert not conflicts("part", "Unknown")
    assert not conflicts("part", "Contract")
    assert not conflicts("any", "Full-time")


def test_preference_text_is_empty_until_something_is_set():
    from app.models import SearchConfig
    assert preference_text(SearchConfig(employment_preference="any")) == ""
    text = preference_text(SearchConfig(employment_preference="part", min_hourly=18.5))
    assert "Part-time only" in text and "18.5" in text


def test_search_drops_the_ruled_out_schedule(monkeypatch):
    from app import providers
    jobs = [{"title": "A", "employment_type": "Full Time"},
            {"title": "B", "employment_type": "Part Time"}, {"title": "C"}]
    monkeypatch.setattr(providers, "_search_provider", lambda *a: (jobs, None))
    results, _ = providers.search_provider("x", {}, [], {"employment_preference": "part"})
    assert [(j["title"], j["employment_type"]) for j in results] == [
        ("B", "Part-time"), ("C", "Unknown")]


@pytest.mark.parametrize("preference, expected", [
    ("part", {"part_time": 1}), ("full", {"full_time": 1, "salary_min": 40000}),
    ("any", {"salary_min": 40000}),
])
def test_adzuna_params_follow_the_preference(monkeypatch, preference, expected):
    from app import providers
    sent = {}

    def fake(_method, _url, params=None, **_kw):
        sent.update(params)
        return type("R", (), {"json": lambda self: {"results": []}})()

    monkeypatch.setattr(providers, "_request", fake)
    providers.search_adzuna({}, "clerk", {
        "location": "Mesa, AZ", "radius_miles": 10, "results_per_query": 5,
        "max_age_days": 7, "min_salary": 40000, "employment_preference": preference})
    keys = ("part_time", "full_time", "salary_min")
    assert {k: sent[k] for k in keys if k in sent} == expected


def test_full_and_part_time_versions_are_both_kept(app_context):
    from app.search import ingest_jobs
    base = {"title": "Teller", "company": "BothCo", "location": "Mesa, AZ", "source": "x"}
    created, skipped = ingest_jobs([
        {**base, "external_id": "f", "employment_type": "Full-time"},
        {**base, "external_id": "p", "employment_type": "Part-time"},
        {**base, "external_id": "u"},
    ])
    assert ([j.employment_type for j in created], skipped) == (["Full-time", "Part-time"], 1)


def test_settings_form_and_jobs_filter(client, app_context):
    login_admin(client)
    admin_client = client
    from app.extensions import db
    from app.models import Job, SearchConfig

    base = {"titles": "clerk", "location": "Mesa, AZ", "country": "US"}
    page = admin_client.post("/settings/search", follow_redirects=True, data={
        **base, "employment_preference": "part", "weekly_hours": "20-25",
        "availability": "mornings", "min_hourly": "$17.50"})
    assert page.status_code == 200
    db.session.expire_all()
    cfg = db.session.get(SearchConfig, 1)
    assert (cfg.employment_preference, cfg.min_hourly) == ("part", 17.5)

    # A form without the schedule fields leaves them alone.
    admin_client.post("/settings/search", data=base)
    db.session.expire_all()
    assert db.session.get(SearchConfig, 1).employment_preference == "part"

    db.session.add_all([
        Job(company="FilterPart", title="t", status="Saved", employment_type="Part-time"),
        Job(company="FilterFull", title="t", status="Saved", employment_type="Full-time")])
    db.session.commit()
    html = admin_client.get("/jobs?type=Part-time&per_page=0").get_data(as_text=True)
    assert "FilterPart" in html and "FilterFull" not in html
    assert "Employment type" in admin_client.get("/export/csv").get_data(as_text=True)
    cfg = db.session.get(SearchConfig, 1)
    cfg.employment_preference = "any"
    db.session.commit()


@pytest.mark.parametrize("preference, expected", [
    ("part", "Part Time"), ("full", "Full Time"), ("any", None)])
def test_himalayas_asks_for_the_schedule(monkeypatch, preference, expected):
    from app import providers
    sent = {}

    def fake(_method, _url, params=None, **_kw):
        sent.update(params)
        return type("R", (), {"json": lambda self: {"jobs": []}})()

    monkeypatch.setattr(providers, "_request", fake)
    providers.search_himalayas({}, "clerk", {"employment_preference": preference})
    assert sent.get("employment_type") == expected
