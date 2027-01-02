"""The jobs.workable.com search source.

The fixture is a real first page of `location=Bengaluru, India`, captured on
2027-01-01 and trimmed to three jobs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import respx

from jobhunter.config import Target
from jobhunter.sources.workable_search import SEARCH_URL, WorkableSearchSource

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "workable_search.json").read_text())


@pytest.fixture
def client(polite_client, monkeypatch):
    # The real 10 s gap is PoliteClient's business, covered in test_http.py.
    monkeypatch.setattr("jobhunter.http.HOST_MIN_INTERVAL", {})
    return polite_client()


def target(**search) -> Target:
    return Target(
        name="Workable (Bengaluru)",
        ats="workable_search",
        search=search or {"location": "Bengaluru, India"},
    )


@respx.mock
async def test_pages_follow_the_token_and_file_jobs_under_their_employers(client):
    respx.get("https://jobs.workable.com/robots.txt").respond(404)
    second = {"jobs": [dict(FIXTURE["jobs"][0], url="https://jobs.workable.com/view/x/y")]}
    route = respx.get(url__startswith=SEARCH_URL).mock(
        side_effect=[respx.MockResponse(200, json=FIXTURE), respx.MockResponse(200, json=second)]
    )

    async with client as c:
        jobs = await WorkableSearchSource().fetch(c, target())

    assert route.call_count == 2, "no nextPageToken on page 2 ends paging"
    assert "pageToken=PAGE2" in str(route.calls[1].request.url)
    assert "location=Bengaluru%2C+India" in str(route.calls[0].request.url)
    assert [j.company_name for j in jobs] == ["Apna", "Seekho", "Stranger Soccer", "Apna"]
    first = jobs[0]
    assert first.source == "workable_search"
    assert first.title == "Content Writer Intern"
    assert first.location == "Bengaluru, Karnataka, India"
    assert first.url.startswith("https://jobs.workable.com/view/")
    assert first.posted_at is not None
    assert first.description and "<" not in first.description


@respx.mock
async def test_an_unknown_filter_is_dropped_not_sent(client, caplog):
    """The endpoint ignores unknown keys and answers unfiltered, so catch typos here."""
    respx.get("https://jobs.workable.com/robots.txt").respond(404)
    route = respx.get(url__startswith=SEARCH_URL).respond(200, json={"jobs": []})

    async with client as c:
        await WorkableSearchSource().fetch(c, target(location="India", keywords="ml"))

    assert "keywords" not in str(route.calls[0].request.url)
    assert "unknown Workable filter" in caplog.text


@respx.mock
async def test_the_page_cap_stops_paging_and_says_so(client, caplog):
    respx.get("https://jobs.workable.com/robots.txt").respond(404)
    route = respx.get(url__startswith=SEARCH_URL).respond(200, json=FIXTURE)

    async with client as c:
        await WorkableSearchSource().fetch(c, target(location="India", max_pages=2))

    assert route.call_count == 2
    assert "2-page cap" in caplog.text
