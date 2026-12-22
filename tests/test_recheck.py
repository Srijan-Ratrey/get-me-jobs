"""`jobhunter recheck`: close FreeHire jobs FreeHire has closed since the scan."""

from __future__ import annotations

import respx
from sqlalchemy import select

from jobhunter import db, pipeline
from jobhunter.config import Target, settings
from jobhunter.models import Job, RawJob

API = "https://freehire.me/api/v1/jobs"


def _add(session, company, slug: str, *, score: int = 80, source: str = "freehire:foundit"):
    job, _ = db.upsert_job(
        session,
        company,
        RawJob(
            source=source,
            external_id=slug,
            title=f"Data Analyst {slug}",
            location="Bengaluru",
            url=f"https://freehire.me/api/v1/go/{slug}?src=web",
        ),
    )
    job.fit_score = score
    return job.id


@respx.mock
async def test_closes_what_freehire_closed_or_lost_and_keeps_the_rest(
    tmp_path, monkeypatch, allow_robots
):
    monkeypatch.setattr(settings, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(settings, "max_retries", 0)  # the 503 fails at once
    allow_robots("https://freehire.me")
    db.init_db(f"sqlite+pysqlite:///{tmp_path / 'r.db'}")
    with db.session_scope() as s:
        acme = db.upsert_company(s, Target(name="Acme"))
        ids = {slug: _add(s, acme, slug) for slug in ("closed", "open", "gone", "flaky")}
        low = _add(s, acme, "lowscore", score=20)
        board = db.upsert_job(
            s, acme, RawJob(source="greenhouse", title="ML", location="Pune", url="https://b/1")
        )[0]
        board.fit_score = 90
    respx.get(f"{API}/closed").respond(200, json={"data": {"closed_at": "2026-12-21T00:00:00Z"}})
    respx.get(f"{API}/open").respond(200, json={"data": {"closed_at": None}})
    respx.get(f"{API}/gone").respond(404, json={"error": "job not found"})
    respx.get(f"{API}/flaky").respond(503)

    dry = await pipeline.run_recheck(50, dry_run=True)
    assert dry == {"checked": 4, "closed": 2, "failed": 1}
    with db.session_scope() as s:
        assert s.scalar(select(Job).where(Job.id == ids["closed"])).closed_at is None

    result = await pipeline.run_recheck(50)
    assert result == {"checked": 4, "closed": 2, "failed": 1}
    with db.session_scope() as s:
        closed = {j.id for j in s.scalars(select(Job).where(Job.closed_at.is_not(None)))}
    # Low scores and direct-board rows are not asked about at all.
    assert closed == {ids["closed"], ids["gone"]}
    assert low not in closed
