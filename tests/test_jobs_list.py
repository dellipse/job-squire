# Copyright (C) 2026 D. Brandmeyer
# Licensed under the GNU Affero General Public License v3 or later.
"""Regression test for the naive/aware datetime TypeError in GET /jobs,
surfaced while building tests/test_destructive_routes.py for the 2026-09-08
pre-prod audit (TEST-01) and left open as a follow-up at the time.

Root cause: app/main.py's _stale_cutoffs() built its cutoffs with
datetime.utcnow() (naive). jobs.py's jobs_list() then compares those cutoffs
directly against Job.created_at/updated_at in Python (jobs.py:281,283) for
every job on the page, to build stale_map -- unconditionally, regardless of
the ?status= filter in use.

Job.created_at/updated_at are written as timezone-aware
(datetime.now(timezone.utc), see models.py) but SQLite has no native
timezone-aware storage type: SQLAlchemy's own bind processor writes a
space-separated string with no offset, which reloads as naive. A value
written any other way -- e.g. a raw UPDATE using Python's isoformat(), which
appends a "+00:00" suffix -- reloads as *aware*, because that suffix is
present in the stored string. Both kinds of rows are valid and can coexist
(a raw SQL backfill/migration is a realistic source), so a page listing both
naive- and aware-reloaded jobs hits a real "can't compare offset-naive and
offset-aware datetimes" TypeError on whichever row doesn't match the cutoff's
naive-ness -- regardless of which side of the mismatch either happens to be
on. The fix must not assume either side is naive or aware; it normalizes
both to aware UTC before comparing.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.extensions import db
from app.models import Job
from tests.conftest import login_admin as _login_admin


def _backdate_via_raw_sql(job_id, days, column="updated_at"):
    """Write a datetime string via a raw SQL UPDATE using Python's
    isoformat() (offset included), the way an out-of-ORM backfill or manual
    fix would -- as opposed to going through Job.updated_at's own ORM
    assignment, which uses SQLAlchemy's own (offset-less) bind processor.
    This is what makes the stored value round-trip as tz-aware while
    ORM-written rows round-trip as naive.
    """
    stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    db.session.execute(
        db.text(f"UPDATE jobs SET {column} = :stamp WHERE id = :job_id"),  # noqa: S608
        {"stamp": stamp, "job_id": job_id},
    )
    db.session.commit()


@pytest.fixture
def mixed_naive_and_aware_jobs(app_context):
    """One job whose updated_at reloads naive (ordinary ORM write, the
    common case) and one whose updated_at reloads tz-aware (raw-SQL write),
    both old enough to be flagged stale -- reproducing the real-world mix.
    """
    naive_job = Job(company="Acme", title="Naive Reload", status="Applied")
    aware_job = Job(company="Acme", title="Aware Reload", status="Applied")
    db.session.add_all([naive_job, aware_job])
    db.session.commit()

    _backdate_via_raw_sql(aware_job.id, days=30)
    # Push the "naive" job's updated_at back too via the ORM's own update
    # path (still an ordinary, offset-less write) so it also qualifies as
    # stale and the comparison is actually exercised for both rows.
    naive_job.updated_at = datetime.now(timezone.utc) - timedelta(days=30)
    db.session.commit()

    return naive_job.id, aware_job.id


def test_jobs_list_does_not_crash_with_mixed_naive_and_aware_updated_at(
    client, mixed_naive_and_aware_jobs,
):
    _login_admin(client)
    resp = client.get("/jobs")
    assert resp.status_code == 200


def test_jobs_list_stale_filter_does_not_crash_with_mixed_updated_at(
    client, mixed_naive_and_aware_jobs,
):
    _login_admin(client)
    resp = client.get("/jobs?status=stale")
    assert resp.status_code == 200
