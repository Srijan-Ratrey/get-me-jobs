"""Persistence: idempotent upserts, stale closing, and the erasure path."""

from __future__ import annotations

from datetime import timezone

import pytest
from sqlalchemy import select

from jobhunter import db
from jobhunter.config import Target
from jobhunter.models import Contact, Job, RawJob


def raw(title: str, location: str = "Bengaluru", **kw) -> RawJob:
    return RawJob(
        source=kw.pop("source", "greenhouse"),
        external_id=kw.pop("external_id", "1"),
        title=title,
        location=location,
        url=kw.pop("url", "https://x/1"),
        **kw,
    )


# --------------------------------------------------------------------------- #
# Companies and jobs
# --------------------------------------------------------------------------- #


def test_upsert_company_does_not_wipe_data_with_a_sparse_target(session):
    full = Target(name="Acme", domain="acme.com", ats="greenhouse", ats_token="acme")
    company = db.upsert_company(session, full)
    assert company.domain == "acme.com"

    # A later YAML entry with only a name must not blank out what we know.
    again = db.upsert_company(session, Target(name="Acme"))
    assert again.id == company.id
    assert again.domain == "acme.com"
    assert again.ats_token == "acme"


def test_upsert_job_is_idempotent(session):
    company = db.upsert_company(session, Target(name="Acme"))
    job, is_new = db.upsert_job(session, company, raw("Data Scientist"))
    assert is_new is True
    first_seen = job.first_seen

    same, is_new = db.upsert_job(session, company, raw("Data Scientist"))
    assert is_new is False
    assert same.id == job.id
    assert same.first_seen == first_seen
    assert session.query(Job).count() == 1


def test_reappearing_job_is_reopened_and_description_backfilled(session):
    company = db.upsert_company(session, Target(name="Acme"))
    job, _ = db.upsert_job(session, company, raw("Data Scientist"))
    db.close_stale_jobs(session, company, {"something-else"})
    assert job.closed_at is not None

    # A source that carries a description fills the gap left by one that did not.
    revived, is_new = db.upsert_job(
        session, company, raw("Data Scientist", source="ashby", description="Python and ML")
    )
    assert is_new is False
    assert revived.closed_at is None
    assert revived.description == "Python and ML"


def test_close_stale_jobs_marks_absent_postings(session):
    company = db.upsert_company(session, Target(name="Acme"))
    kept, _ = db.upsert_job(session, company, raw("Data Scientist"))
    gone, _ = db.upsert_job(session, company, raw("ML Engineer"))

    closed = db.close_stale_jobs(session, company, {kept.content_hash})
    assert closed == 1
    assert kept.closed_at is None
    assert gone.closed_at is not None
    # Rows are never deleted: a posting vanishing is itself signal.
    assert session.query(Job).count() == 2


def test_close_stale_jobs_with_empty_set_closes_everything(session):
    """Documents the hazard the scan pipeline must avoid.

    An empty seen-set means "nothing was found", which for this function means
    "close it all". That is correct only after a *successful* fetch, which is why
    pipeline.run_scan skips this call for any target that raised.
    """
    company = db.upsert_company(session, Target(name="Acme"))
    db.upsert_job(session, company, raw("Data Scientist"))
    db.upsert_job(session, company, raw("ML Engineer"))
    assert db.close_stale_jobs(session, company, set()) == 2


def test_a_row_stored_before_its_source_gave_years_gets_them_when_seen_again(session):
    company = db.upsert_company(session, Target(name="Acme"))
    job, _ = db.upsert_job(session, company, raw("Data Scientist"))
    assert (job.min_years, job.seniority) == (None, None)

    db.upsert_job(session, company, raw("Data Scientist", min_years=5, seniority_hint="senior"))
    assert (job.min_years, job.seniority) == (5, "senior")


async def test_a_scan_that_returns_nothing_keeps_a_boards_jobs_open(session, monkeypatch):
    """FreeHire parsed 0 rows from a good response on 2026-11-30, without raising.

    Zero postings from a board that had open jobs is an error, not an empty board.
    """
    from jobhunter import pipeline

    acme = Target(name="Acme", ats="greenhouse", ats_token="acme")
    db.upsert_job(session, db.upsert_company(session, acme), raw("Data Scientist"))
    session.commit()

    async def nothing(client, target):
        return []

    monkeypatch.setattr(pipeline, "fetch_target", nothing)
    empty = Target(name="Empty", ats="greenhouse", ats_token="empty")
    result = await pipeline.run_scan([acme, empty])

    assert result.errors == [
        {
            "company": "Acme",
            "error": "SourceUnavailable",
            "detail": "0 postings returned; 1 were open",
        }
    ]  # a board with nothing open has nothing to lose
    assert session.scalar(select(Job.closed_at)) is None


def test_close_unseen_jobs_closes_only_jobs_missed_by_recent_runs(session):
    from datetime import timedelta

    from jobhunter.models import Run, utcnow

    company = db.upsert_company(session, Target(name="Acme"))
    gone, _ = db.upsert_job(session, company, raw("Data Scientist"))
    kept, _ = db.upsert_job(session, company, raw("ML Engineer"))
    now = utcnow()
    gone.last_seen = now - timedelta(days=20)  # board 404ing since
    kept.last_seen = now

    # The scan in progress, whose sweep this is, is not finished yet.
    session.add(Run(started_at=now - timedelta(hours=1)))
    session.flush()
    assert db.close_unseen_jobs(session) == 0  # no earlier scan to judge by

    previous = now - timedelta(days=1)
    seen_last_scan, _ = db.upsert_job(session, company, raw("Analyst"))
    seen_last_scan.last_seen = previous + timedelta(minutes=5)  # then dropped today
    session.add(Run(started_at=previous, finished_at=previous + timedelta(minutes=30)))
    session.flush()
    assert db.close_unseen_jobs(session) == 1  # this scan and the last both missed it
    assert gone.closed_at is not None
    assert kept.closed_at is None
    assert seen_last_scan.closed_at is None  # missed by this scan only


def test_a_partial_scan_does_not_count_toward_closing_unseen_jobs(session):
    """A FreeHire-only scan on Dec 1 kept postings dead since then open past Dec 13."""
    from datetime import timedelta

    from jobhunter.models import Run, utcnow

    company = db.upsert_company(session, Target(name="Acme"))
    dead, _ = db.upsert_job(session, company, raw("Data Scientist"))
    now = utcnow()
    dead.last_seen = now - timedelta(days=14)  # seen by the partial scan, never since
    session.add(Run(kind="scan-partial", started_at=dead.last_seen, finished_at=dead.last_seen))
    session.add(Run(started_at=now - timedelta(days=6), finished_at=now - timedelta(days=6)))
    session.add(Run(started_at=now - timedelta(days=2), finished_at=now - timedelta(days=2)))
    session.flush()

    assert db.close_unseen_jobs(session) == 1  # missed by both full scans


def test_close_stale_jobs_is_scoped_to_one_company(session):
    acme = db.upsert_company(session, Target(name="Acme"))
    globex = db.upsert_company(session, Target(name="Globex"))
    db.upsert_job(session, acme, raw("Data Scientist"))
    other, _ = db.upsert_job(session, globex, raw("Data Scientist"))

    db.close_stale_jobs(session, acme, set())
    assert other.closed_at is None


def test_a_board_does_not_close_what_freehire_found_elsewhere(session):
    """FreeHire would reopen it next run; the final state was a race."""
    acme = db.upsert_company(session, Target(name="Acme"))
    direct, _ = db.upsert_job(session, acme, raw("Data Scientist"))
    elsewhere, _ = db.upsert_job(
        session, acme, raw("ML Engineer", source="freehire:naukri", url="https://naukri/1")
    )

    bare, _ = db.upsert_job(  # a FreeHire row with no upstream source
        session, acme, raw("NLP Engineer", source="freehire", url="https://freehire/2")
    )

    assert db.close_stale_jobs(session, acme, set()) == 1
    assert direct.closed_at is not None
    assert elsewhere.closed_at is None and bare.closed_at is None


# --------------------------------------------------------------------------- #
# Contacts, provenance, suppression
# --------------------------------------------------------------------------- #


def test_upsert_contact_requires_provenance(session):
    company = db.upsert_company(session, Target(name="Acme"))
    with pytest.raises(ValueError, match="source_url is required"):
        db.upsert_contact(
            session, company, email="careers@acme.com", discovery_method="scraped", source_url=None
        )
    with pytest.raises(ValueError, match="discovery_method is required"):
        db.upsert_contact(
            session,
            company,
            email="careers@acme.com",
            discovery_method="",
            source_url="https://acme.com/careers",
        )
    assert session.query(Contact).count() == 0


def test_upsert_contact_normalizes_and_dedupes(session):
    company = db.upsert_company(session, Target(name="Acme"))
    first = db.upsert_contact(
        session,
        company,
        email="Careers@Acme.com",
        discovery_method="scraped:text",
        source_url="https://acme.com/careers",
        confidence=0.95,
    )
    assert first is not None and first.email == "careers@acme.com"

    again = db.upsert_contact(
        session,
        company,
        email="careers@acme.com",
        discovery_method="scraped:mailto",
        source_url="https://acme.com/jobs",
        confidence=0.95,
    )
    assert again.id == first.id
    assert session.query(Contact).count() == 1


def test_weaker_sighting_does_not_downgrade_a_stronger_one(session):
    company = db.upsert_company(session, Target(name="Acme"))
    db.upsert_contact(
        session,
        company,
        email="careers@acme.com",
        discovery_method="scraped:mailto",
        source_url="https://acme.com/careers",
        confidence=0.95,
    )
    db.upsert_contact(
        session,
        company,
        email="careers@acme.com",
        discovery_method="pattern:first.last",
        source_url="https://acme.com/team",
        confidence=0.14,
    )
    contact = session.query(Contact).one()
    assert contact.confidence == 0.95
    assert contact.discovery_method == "scraped:mailto"


def test_purge_deletes_and_suppresses_rediscovery(session):
    company = db.upsert_company(session, Target(name="Acme"))
    db.upsert_contact(
        session,
        company,
        email="anna@acme.com",
        discovery_method="scraped:text",
        source_url="https://acme.com/team",
        confidence=0.6,
    )
    assert db.purge_contact(session, "anna@acme.com") == 1
    assert session.query(Contact).count() == 0
    assert db.is_suppressed(session, "anna@acme.com") is True

    # A later run must not bring the address back.
    assert (
        db.upsert_contact(
            session,
            company,
            email="ANNA@acme.com",
            discovery_method="scraped:text",
            source_url="https://acme.com/team",
            confidence=0.9,
        )
        is None
    )
    assert session.query(Contact).count() == 0


def test_suppression_stores_a_hash_not_the_address(session):
    from jobhunter.models import Suppression

    db.add_suppression(session, "secret@acme.com")
    stored = session.query(Suppression).one()
    assert "secret" not in stored.email_hash
    assert "acme" not in stored.email_hash
    assert len(stored.email_hash) == 64


def test_add_suppression_is_idempotent(session):
    from jobhunter.models import Suppression

    db.add_suppression(session, "x@acme.com")
    db.add_suppression(session, "X@Acme.com  ")
    assert session.query(Suppression).count() == 1


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


def test_run_lifecycle(session):
    run = db.start_run(session)
    assert run.finished_at is None
    db.finish_run(session, run, jobs_seen=10, jobs_new=3, errors=[{"company": "X"}])
    assert run.finished_at is not None
    assert (run.jobs_seen, run.jobs_new) == (10, 3)
    assert run.errors == [{"company": "X"}]


# --------------------------------------------------------------------------- #
# --since parsing
# --------------------------------------------------------------------------- #


def test_resolve_since_durations_and_dates(session):
    from datetime import datetime, timedelta, timezone

    from jobhunter.pipeline import resolve_since

    assert resolve_since(None) is None

    now = datetime.now(timezone.utc)
    week = resolve_since("7d")
    assert week is not None and abs((now - week) - timedelta(days=7)).total_seconds() < 5
    assert abs((now - resolve_since("24h")) - timedelta(hours=24)).total_seconds() < 5
    assert abs((now - resolve_since("2w")) - timedelta(weeks=2)).total_seconds() < 5

    # Always UTC, so a cutoff compares cleanly with any column, loaded or not.
    for value in ("7d", "2026-07-30", "2026-07-30T12:00:00+05:30"):
        assert resolve_since(value).tzinfo is timezone.utc
    assert resolve_since("2026-07-30T12:00:00+05:30") == datetime(
        2026, 7, 30, 6, 30, tzinfo=timezone.utc
    )


def test_resolve_since_last_scan_uses_the_latest_run(session):
    from jobhunter.pipeline import resolve_since

    db.start_run(session)
    run = db.start_run(session)
    session.commit()

    cutoff = resolve_since("last-scan")
    assert cutoff is not None and cutoff.tzinfo is timezone.utc
    assert cutoff == run.started_at


def test_a_contacts_run_is_not_the_last_scan(session):
    from jobhunter.pipeline import resolve_since

    scan = db.start_run(session)
    db.start_run(session, kind="contacts")
    session.commit()

    assert resolve_since("last-scan") == scan.started_at


def test_persistent_failures_needs_the_same_target_failing_every_run(session):
    def finished_scan(*failed: str, kind: str = "scan") -> None:
        run = db.start_run(session, kind=kind)
        db.finish_run(session, run, errors=[{"company": name} for name in failed])

    finished_scan("Postman", "Flaky")
    finished_scan("Postman")
    assert db.persistent_failures(session) == [], "two runs is not enough history"

    finished_scan("Postman", "Flaky")
    finished_scan(kind="contacts")  # not a scan: must not break the streak
    assert db.persistent_failures(session) == ["Postman"]


def test_resolve_since_rejects_nonsense(session):
    from jobhunter.pipeline import resolve_since

    with pytest.raises(ValueError, match="cannot parse"):
        resolve_since("whenever")


def test_since_filter_selects_only_newer_jobs(session):
    from datetime import datetime, timedelta, timezone

    from jobhunter.export import collect_rows

    company = db.upsert_company(session, Target(name="Acme"))
    old, _ = db.upsert_job(session, company, raw("Old Role"))
    db.upsert_job(session, company, raw("New Role"))
    old.first_seen = datetime(2020, 1, 1, tzinfo=timezone.utc)
    session.commit()

    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    titles = {r["title"] for r in collect_rows(since=cutoff)}
    assert titles == {"New Role"}
    assert len(collect_rows()) == 2


def test_run_starts_before_the_jobs_it_records(session):
    """`--since last-scan` is worthless if the run row is written afterwards.

    Regression test: the run row used to be created after scanning finished, so
    its started_at landed milliseconds *after* the last job insert and
    resolve_since("last-scan") matched nothing — reporting "no new jobs" for a
    scan that had just found 819.
    """
    from jobhunter.pipeline import resolve_since

    run = db.start_run(session)
    company = db.upsert_company(session, Target(name="Acme"))
    job, _ = db.upsert_job(session, company, raw("Data Scientist"))
    db.finish_run(session, run, jobs_seen=1, jobs_new=1)
    session.commit()

    cutoff = resolve_since("last-scan")
    assert cutoff is not None
    assert cutoff <= job.first_seen, (
        "the run must start before the jobs it reports, or --since last-scan hides them"
    )


def test_the_same_url_from_two_sources_is_one_job_even_when_locations_differ(session):
    """Zoho and FreeHire spell one place two ways; the hash includes location."""
    acme = db.upsert_company(session, Target(name="Acme"))
    url = "https://acme.zohorecruit.com/jobs/Careers/1"
    first, new1 = db.upsert_job(
        session,
        acme,
        raw(
            "Junior AI Engineer",
            "Bangalore North | Karnataka | India",
            url=url,
            source="zoho_recruit",
        ),
    )
    second, new2 = db.upsert_job(
        session,
        acme,
        raw("Junior AI Engineer", "Bangalore North, India", url=url, source="freehire:zohorecruit"),
    )
    assert new1 and not new2 and second.id == first.id


def test_one_careers_page_url_for_several_roles_does_not_merge_them(session):
    """A careers page listing roles inline gives every posting the page's URL."""
    acme = db.upsert_company(session, Target(name="Acme"))
    page = "https://acme.com/careers"
    a, _ = db.upsert_job(session, acme, raw("Data Scientist", url=page, source="careers_page"))
    b, new = db.upsert_job(session, acme, raw("ML Engineer", url=page, source="careers_page"))
    assert new and a.id != b.id


def test_described_postings_lists_only_open_described_rows_of_the_given_sources(session):
    acme = db.upsert_company(session, Target(name="Acme"))
    db.upsert_job(
        session,
        acme,
        raw("ML Engineer", source="workday", external_id="/job/a", description="Text " * 100),
    )
    # Oracle's one-line summary, stored past the detail cap, is not a description.
    stub, _ = db.upsert_job(
        session,
        acme,
        raw(
            "Data Scientist",
            source="workday",
            external_id="/job/b",
            url="https://x/2",
            description="Join our team.",
        ),
    )
    closed, _ = db.upsert_job(
        session,
        acme,
        raw(
            "NLP Engineer",
            source="workday",
            external_id="/job/c",
            url="https://x/3",
            description="T",
        ),
    )
    closed.closed_at = closed.first_seen
    db.upsert_job(
        session,
        acme,
        raw(
            "AI Engineer",
            source="freehire:workday",
            external_id="fh",
            url="https://x/4",
            description="T",
        ),
    )

    assert db.described_postings(session, {"workday"}) == {"Acme": {"/job/a"}}

    # Its full text, fetched by a later scan, replaces the summary.
    full = "Full description. " * 30
    db.upsert_job(
        session,
        acme,
        raw(
            "Data Scientist",
            source="workday",
            external_id="/job/b",
            url="https://x/2",
            description=full,
        ),
    )
    assert stub.description == full
    assert db.described_postings(session, {"workday"}) == {"Acme": {"/job/a", "/job/b"}}


def test_prune_deletes_long_closed_jobs_but_keeps_recent_open_and_marked_ones(session):
    from datetime import datetime, timedelta

    from jobhunter.models import Application

    acme = db.upsert_company(session, Target(name="Acme"))
    long_ago = datetime.now(timezone.utc) - timedelta(days=60)
    jobs = {}
    for i, name in enumerate(["old", "marked", "recent", "open"]):
        jobs[name], _ = db.upsert_job(
            session, acme, raw(name, url=f"https://x/{i}", external_id=str(i))
        )
    for name in ("old", "marked"):
        jobs[name].closed_at = long_ago
    jobs["recent"].closed_at = datetime.now(timezone.utc) - timedelta(days=5)
    session.add(Application(job_id=jobs["marked"].id, status="submitted"))
    session.flush()

    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    assert db.prune_closed_jobs(session, cutoff, dry_run=True) == 1
    assert session.query(Job).count() == 4
    assert db.prune_closed_jobs(session, cutoff) == 1
    session.expire_all()
    assert {j.title for j in session.query(Job)} == {"marked", "recent", "open"}


def test_a_repost_from_the_same_source_takes_the_new_link(session):
    acme = db.upsert_company(session, Target(name="Acme"))
    job, _ = db.upsert_job(
        session, acme, raw("Data Analyst", source="freehire:foundit", url="https://f/go/old")
    )
    again, is_new = db.upsert_job(
        session,
        acme,
        raw("Data Analyst", source="freehire:foundit", url="https://f/go/new", external_id="2"),
    )
    assert again.id == job.id and not is_new
    assert (job.url, job.external_id) == ("https://f/go/new", "2")


def test_the_same_posting_from_another_source_keeps_its_link(session):
    acme = db.upsert_company(session, Target(name="Acme"))
    job, _ = db.upsert_job(session, acme, raw("Data Analyst", url="https://board/1"))
    db.upsert_job(
        session, acme, raw("Data Analyst", source="freehire:greenhouse", url="https://f/go/x")
    )
    assert job.url == "https://board/1"
