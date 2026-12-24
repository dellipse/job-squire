"""The kit's salary floor is optional."""
from sqlalchemy import text


def test_no_floor_means_no_salary_floor_checks():
    from app.kits import render_kit_instructions
    out = render_kit_instructions(None)
    assert "SALARY WARNING" not in out and "%%" not in out
    assert "salary benchmarks" in out  # market research stays


def test_floor_is_applied_when_set():
    from app.kits import render_kit_instructions
    out = render_kit_instructions(45000)
    assert "$45,000" in out and "SALARY WARNING" in out and "%%" not in out


def test_old_default_is_cleared_once(app_context):
    from app import _run_migrations
    from app.extensions import db
    from app.models import KitConfig

    KitConfig.query.delete()
    db.session.add(KitConfig(id=1, fit_salary_floor=60000))
    db.session.commit()
    # An upgraded install: the row predates the marker column.
    db.session.execute(text("UPDATE kit_config SET floor_default_cleared = NULL"))
    db.session.commit()

    _run_migrations()
    db.session.expire_all()
    row = db.session.get(KitConfig, 1)
    assert row.fit_salary_floor is None

    row.fit_salary_floor = 60000  # chosen on purpose afterwards
    db.session.commit()
    _run_migrations()
    db.session.expire_all()
    assert db.session.get(KitConfig, 1).fit_salary_floor == 60000
