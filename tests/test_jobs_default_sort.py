from datetime import datetime, timedelta, timezone

from app import db
from app.models import Job
from tests.conftest import login_admin


def test_jobs_page_defaults_to_best_fit_then_newest(app, client):
    login_admin(client)
    now = datetime.now(timezone.utc)
    rows = [("Sortco-unscored", None, 0), ("Sortco-low", 3, 0),
            ("Sortco-high-old", 9, 5), ("Sortco-high-new", 9, 1), ("Sortco-top", 10, 9)]
    with app.app_context():
        for company, score, age in rows:
            db.session.add(Job(company=company, title="Sort test", status="Saved",
                               ai_fit_score=score, created_at=now - timedelta(days=age)))
        db.session.commit()
    try:
        html = client.get("/jobs?per_page=0&q=Sortco").get_data(as_text=True)
        order = sorted((name for name, _, _ in rows), key=html.index)
        assert order == ["Sortco-top", "Sortco-high-new", "Sortco-high-old",
                         "Sortco-low", "Sortco-unscored"]
        assert "Clear sort" not in html
    finally:
        with app.app_context():
            Job.query.filter(Job.company.like("Sortco-%")).delete(synchronize_session=False)
            db.session.commit()
