from app import db
from app.links import search_url
from app.models import Job
from app.notify import build_digest
from tests.conftest import login_admin


def _job(source):
    return Job(company='Acme "West"', title="Clerk", location="Mesa, AZ", source=source,
               url="https://jooble.org/jdp/1", salary="", status="Saved")


def test_only_jooble_jobs_get_a_search_link():
    assert search_url(_job("jooble")) == (
        "https://jooble.org/SearchResult?ukw=Clerk+Acme+%22West%22&rgns=Mesa%2C+AZ")
    assert search_url(_job("jsearch")) == ""


def test_digest_uses_the_search_link_for_jooble():
    _, text, html = build_digest([_job("jooble")])
    assert "jooble.org/SearchResult" in text and "jooble.org/jdp" not in text
    assert "Search for this job" in html


def test_job_page_shows_search_and_keeps_the_jooble_link(app, client):
    login_admin(client)
    with app.app_context():
        job = _job("jooble")
        db.session.add(job)
        db.session.commit()
        job_id = job.id
    try:
        page = client.get(f"/jobs/{job_id}").get_data(as_text=True)
        assert "Search for this job" in page and "https://jooble.org/jdp/1" in page
        assert "View posting" not in page
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Job, job_id))
            db.session.commit()
