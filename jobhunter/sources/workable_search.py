"""Workable's job search (jobs.workable.com): every Workable employer, one query.

The per-company adapter in workable.py needs an account slug, and the search
never reveals one. So this reads the search itself, as a catalogue like
FreeHire. It calls the JSON endpoint the search page loads its results from. The
page's robots.txt disallows `/search?…` but not `/api/`, and the terms for job
seekers do not restrict automated reading (checked 2027-01-01).

Workable throttles hard: ~50 requests at 1/s got this IP 429'd for minutes on
2027-01-01, so PoliteClient spaces this host 10 s apart (HOST_MIN_INTERVAL) and
targets should be narrow keyword searches of a page or two each, never a whole
city's catalogue (Bengaluru alone is 41 pages):

    - name: Workable (Bengaluru, data scientist)
      ats: workable_search
      search:
        location: Bengaluru, India
        query: data scientist

    - name: Workable (India remote, data scientist)
      ats: workable_search
      search: {location: India, workplace: remote, query: data scientist}
"""

from __future__ import annotations

import logging
from urllib.parse import urlencode

import httpx

from ..config import Target
from ..http import PoliteClient, SourceUnavailable
from ..models import RawJob
from .base import html_to_text, normalize_text, parse_iso

log = logging.getLogger(__name__)

SEARCH_URL = "https://jobs.workable.com/api/v1/jobs"
# Filters the endpoint reads. It ignores anything else and answers unfiltered, so
# a misspelt key would look like success.
KNOWN_PARAMS = frozenset({"location", "query", "workplace"})  # workplace: remote|hybrid|on_site
DEFAULT_MAX_PAGES = 3  # 20 jobs a page; a keyword search is one or two


class WorkableSearchSource:
    """Search jobs.workable.com. Yields postings from many companies."""

    name = "workable_search"
    is_catalogue = True  # see FreeHireSource: file under employers, never close-stale

    def matches(self, target: Target) -> bool:
        return (target.ats or "").lower() == self.name

    async def fetch(self, client: PoliteClient, target: Target) -> list[RawJob]:
        search = dict(target.search or {})
        max_pages = int(search.pop("max_pages", DEFAULT_MAX_PAGES))
        for key in set(search) - KNOWN_PARAMS:
            log.warning("%s: ignoring unknown Workable filter %r", target.name, search.pop(key))

        jobs: dict[str, RawJob] = {}
        token = None
        for _ in range(max_pages):
            query = urlencode({**search, **({"pageToken": token} if token else {})})
            try:
                payload = await client.get_json(f"{SEARCH_URL}?{query}")
            except httpx.HTTPError as exc:
                raise SourceUnavailable(f"workable search failed: {exc}") from exc
            if not isinstance(payload, dict):
                raise SourceUnavailable(f"workable returned {type(payload).__name__}")
            for row in payload.get("jobs") or []:
                raw = _to_raw(row)
                if raw is not None:
                    jobs.setdefault(raw.url, raw)
            token = payload.get("nextPageToken")
            if not token or not payload.get("jobs"):
                break
        else:
            log.warning(
                "%s: stopped at the %d-page cap; raise search.max_pages to see the rest",
                target.name,
                max_pages,
            )
        return list(jobs.values())


def _to_raw(row: dict) -> RawJob | None:
    url, title = row.get("url"), normalize_text(row.get("title"))
    if not url or not title:
        return None
    # Years of experience usually sit under requirements, so score on both.
    body = "".join(row.get(k) or "" for k in ("description", "requirementsSection"))
    return RawJob(
        source="workable_search",
        external_id=row.get("id"),
        title=title,
        company_name=normalize_text((row.get("company") or {}).get("title")),
        location=normalize_text("; ".join(row.get("locations") or [])),
        description=html_to_text(body),
        url=url,
        posted_at=parse_iso(row.get("created")),
        remote=row.get("workplace") == "remote" or None,
    )
