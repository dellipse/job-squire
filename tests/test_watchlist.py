"""Company watchlist. No test here touches the network."""
import pytest
import requests

from app import watchlist
from app.extensions import db
from app.models import ProviderCredential, SearchConfig
from tests.conftest import login_admin


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(watchlist, "PAUSE_SECONDS", 0)


@pytest.mark.parametrize("url,adapter", [
    ("https://boards.greenhouse.io/acme", "greenhouse"),
    ("https://jobs.lever.co/acme/123", "lever"),
    ("https://jobs.ashbyhq.com/acme", "ashby"),
    ("https://acme.wd5.myworkdayjobs.com/en-US/Careers", "workday"),
    ("https://example.com/careers", None),
    ("https://jobs.lever.co.evil.test/acme", None),
    ("https://acme.wd5.myworkdayjobs.com.evil.test/x", None),
])
def test_only_known_hosts_are_searchable(url, adapter):
    assert watchlist.company_from_url("Acme", url)["adapter"] == adapter


def test_non_http_address_is_rejected():
    assert watchlist.company_from_url("Acme", "file:///etc/passwd") is None


def test_title_and_location_matching():
    assert watchlist.title_matches("Flight Attendant - Base LAS", ["flight attendant"])
    assert not watchlist.title_matches("Flight Instructor", ["flight attendant"])
    assert watchlist.location_matches("LAS VEGAS, Nevada, United States", ["NV"])
    assert watchlist.location_matches("Las Vegas, NV", ["Nevada"])
    assert not watchlist.location_matches("Denver, CO", ["NV"])
    assert not watchlist.location_matches("Jobs in Ohio", ["IN"])
    assert watchlist.location_matches("2 Locations", ["NV"])


def test_search_company_filters_and_skips_saved(monkeypatch):
    jobs = [{"id": i, "title": t, "location": loc, "url": f"u{i}"} for i, t, loc in (
        (1, "Flight Attendant", "Las Vegas, NV"), (2, "Pilot", "Las Vegas, NV"),
        (3, "Flight Attendant", "Denver, CO"), (4, "Lead Flight Attendant", "Reno, NV"))]
    monkeypatch.setitem(watchlist._ADAPTERS, "lever", lambda p, k: iter(jobs))
    company = watchlist.company_from_url("Acme", "https://jobs.lever.co/acme")
    found = watchlist.search_company(company, ["flight attendant"], ["NV"],
                                     seen=lambda _c, title, _e, _loc: title.startswith("Lead"))
    assert [j["external_id"] for j in found] == ["custom:acme:1"]


def test_successfactors_feed_is_parsed(monkeypatch):
    feed = (b'<rss xmlns:g="http://base.google.com/ns/1.0"><channel><item>'
            b"<title>Ramp Agent (Long Island City, NY, US, 11101)</title>"
            b"<link>https://x.test/1</link><g:id>77</g:id></item></channel></rss>")
    monkeypatch.setattr(watchlist, "_fetch",
                        lambda *a, **k: type("R", (), {"content": feed})())
    (job,) = watchlist._successfactors({"host": "x.test"}, [])
    assert (job["id"], job["title"], job["location"]) == (
        "77", "Ramp Agent", "Long Island City, NY, US, 11101")


def test_one_failing_company_does_not_stop_the_rest(monkeypatch):
    def one(company, *_a):
        if company["key"] == "allegiant":
            raise ValueError("boom")
        return [{"title": "ok"}]

    monkeypatch.setattr(watchlist, "search_company", one)
    settings = watchlist.load_settings('{"selected": ["allegiant", "united"]}')
    results, err = watchlist.search(["pilot"], settings)
    assert results == [{"title": "ok"}] and "Allegiant" in err


def test_damaged_settings_are_ignored():
    for raw in ("", "nonsense", "[1]", '{"selected": ["nope"]}'):
        assert watchlist.load_settings(raw)["selected"] == []


def test_saving_companies_switches_the_source_on_and_off(app, client):
    login_admin(client)

    def state():
        with app.app_context():
            row = ProviderCredential.query.filter_by(provider="watchlist").first()
            saved = watchlist.load_settings(db.session.get(SearchConfig, 1).watchlist)
            return row.enabled, saved["selected"]

    client.post("/settings/watchlist", data={"company": ["southwest", "delta"]})
    assert state() == (True, ["southwest", "delta"])
    assert "Company watchlist" in client.get("/settings").get_data(as_text=True)
    client.post("/settings/watchlist", data={"company": ["delta"]})
    assert state() == (False, ["delta"])
    client.post("/settings/watchlist", data={})


def test_one_employer_outage_does_not_pause_the_watchlist(monkeypatch):
    def down(*_a):
        response = requests.models.Response()
        response.status_code = 503
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(watchlist, "search_company", down)
    _, err = watchlist.search(["pilot"], watchlist.load_settings('{"selected": ["united"]}'))
    assert "503" not in err and "service unavailable" not in err.lower()
