"""Workday's CXS search API, the JSON endpoint behind every *.myworkdayjobs.com board.

See docs/sources.md. A target names its board by URL, in `ats_token` or
`careers_url`:

    - name: Genpact
      ats: workday
      ats_token: https://genpact.wd108.myworkdayjobs.com/External_Careers

The listing carries no description, so each posting costs one more request, and
at one request per second a 1,779-posting board would take half an hour.
`search.locations` keeps that to the postings worth scoring. The listing itself
is filtered on the server when the board offers a location facet naming a
wanted place: RTX lists 3,644 postings worldwide in 183 pages, and boards past
2,000 (Hitachi, Airbus) stop there, so India postings beyond it were never seen.
A board without such a facet is listed whole. Then a posting is fetched in full
only when its listed location matches, and `max_details` caps what is left. It defaults to the profile's locations (see `run_scan`), which is
exactly the scorer's gate, so the filter drops nothing that could have scored.
`search.exclude_titles` (by default the profile's exclude_keywords) skips the
description of a posting its title already zeroes; the posting is still kept. Past the cap a posting is still returned, without a description,
because leaving it out would make stale-closing mark a live job closed.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from ..config import Target
from ..http import PoliteClient, RobotsDisallowed, SourceUnavailable
from ..matching.scorer import matches_location, title_excluded
from ..models import RawJob
from .base import html_to_text, join_locations, parse_iso, warn_if_capped

log = logging.getLogger(__name__)

# The locale segment is optional and ignored: one board answers every locale.
BOARD = re.compile(
    r"^(?:https?://)?(?P<host>(?P<tenant>[\w-]+)\.wd\d+\.myworkdayjobs\.com)"
    r"(?:/[a-z]{2}-[A-Z]{2})?/(?P<site>[\w-]+)"
)
# The listing says "2 Locations" instead of naming them; only the detail does.
SEVERAL_PLACES = re.compile(r"^\d+ Locations?$")
POSTED_DAYS_AGO = re.compile(r"Posted (\d+) Days? Ago")

PAGE_SIZE = 20  # the endpoint rejects anything larger
# ponytail: the cap always spends itself on the first N postings in list order,
# so on a big board the same N are re-described each scan (cache TTL aside) and
# the rest never are. Adapters cannot see the DB; the upgrade is to pass the
# URLs already described in as a search default and skip them.
DEFAULT_MAX_DETAILS = 50


@dataclass(frozen=True)
class Board:
    host: str
    tenant: str
    site: str

    @property
    def url(self) -> str:
        return f"https://{self.host}/{self.site}"

    @property
    def api(self) -> str:
        return f"https://{self.host}/wday/cxs/{self.tenant}/{self.site}"


def parse_board(value: str | None) -> Board | None:
    if not value or not (m := BOARD.match(value.strip())):
        return None
    return Board(host=m["host"], tenant=m["tenant"], site=m["site"])


class WorkdaySource:
    name = "workday"

    def matches(self, target: Target) -> bool:
        return (target.ats or "").lower() == self.name

    async def fetch(self, client: PoliteClient, target: Target) -> list[RawJob]:
        board = parse_board(target.ats_token) or parse_board(target.careers_url)
        if board is None:
            raise SourceUnavailable(
                f"{target.name}: workday needs a https://<tenant>.wdN.myworkdayjobs.com/<site> URL"
            )
        # The API path is never in robots.txt; the board's public path is.
        # With the trailing slash: "Disallow: /2/" does not cover "/2".
        if not await client.allowed(f"{board.url}/"):
            raise RobotsDisallowed(board.url)

        wanted = list(target.search.get("locations") or [])
        skip_titles = list(target.search.get("exclude_titles") or [])
        max_details = int(target.search.get("max_details", DEFAULT_MAX_DETAILS))

        jobs: list[RawJob] = []
        details = 0
        for posting in await _list(client, board, target.name, wanted):
            listed = posting.get("locationsText") or ""
            several = bool(SEVERAL_PLACES.match(listed))
            if wanted and not several and not matches_location(listed, False, wanted):
                continue
            info = None
            if details < max_details and not title_excluded(posting["title"], skip_titles):
                details += 1
                info = await _detail(client, board, posting["externalPath"], target.name)
            if wanted and several and info and not _wanted_detail(info, wanted):
                # The detail names the places, and none is wanted. Without a
                # detail it stays: dropping an unconfirmed posting would make
                # stale-closing report a live job filled.
                continue
            jobs.append(_to_raw(board, posting, info))

        warn_if_capped(target.name, details, max_details)
        return jobs


async def _list(client: PoliteClient, board: Board, who: str, wanted: list[str]) -> list[dict]:
    first = await _page(client, board, who, 0, {})
    applied = _location_facet(first.get("facets") or [], wanted)
    if applied and (postings := await _walk(client, board, who, applied)):
        return postings
    if applied:
        # The facet counted wanted postings, yet filtering by it found none:
        # Baker Hughes ignores the facets nested in its locationMainGroup.
        log.warning("%s: location facet %s matched nothing; listing the whole board", who, applied)
    elif wanted:
        log.info("%s: no location facet names %s; listing the whole board", who, wanted)
    return await _walk(client, board, who, {}, first)


async def _page(client: PoliteClient, board: Board, who: str, offset: int, applied: dict) -> dict:
    payload = {"appliedFacets": applied, "limit": PAGE_SIZE, "offset": offset, "searchText": ""}
    try:
        return await client.post_json(f"{board.api}/jobs", payload)
    except httpx.HTTPError as exc:
        raise SourceUnavailable(f"{who}: workday fetch failed: {exc}") from exc


async def _walk(
    client: PoliteClient, board: Board, who: str, applied: dict, first: dict | None = None
) -> list[dict]:
    postings: list[dict] = []
    seen: set[str] = set()
    total: int | None = None
    offset = 0
    while True:
        page = (
            first
            if offset == 0 and first is not None
            else await _page(client, board, who, offset, applied)
        )
        rows = page.get("jobPostings") or []
        # Only the first page reports the real total; later ones send 0.
        total = total if total is not None else page.get("total")
        fresh = [r for r in rows if r.get("externalPath") and r["externalPath"] not in seen]
        seen.update(r["externalPath"] for r in fresh)
        postings.extend(fresh)
        offset += PAGE_SIZE
        # Some tenants stop paginating at offset 2000 and replay page one instead,
        # which is why a page with nothing new also ends the walk.
        if len(rows) < PAGE_SIZE or not fresh or (total and offset >= total):
            return postings


def _location_facet(facets: list[dict], wanted: list[str]) -> dict[str, list[str]]:
    """The appliedFacets that list only wanted places, or {} when no facet names one.

    Tenants name the facet differently (locations, locationCountry, Location_Country)
    and some nest it in a group, so any facet whose parameter mentions a location or
    country counts. Values within one facet are ORed; across facets ANDed, so only
    one is used: the one whose matching values cover the most postings.
    """
    if not wanted:
        return {}
    best: dict[str, list[str]] = {}
    best_count = 0
    queue = list(facets)  # breadth first: on a tie, a top-level facet wins
    while queue:
        facet = queue.pop(0)
        values = facet.get("values") or []
        if values and "facetParameter" in values[0]:
            queue.extend(values)  # a group of facets, not a facet
            continue
        param = facet.get("facetParameter") or ""
        if not re.search("location|country", param, re.IGNORECASE):
            continue
        hits = [
            v
            for v in values
            if v.get("id") and matches_location(v.get("descriptor"), False, wanted)
        ]
        count = sum(v.get("count") or 0 for v in hits)
        if count > best_count:
            best, best_count = {param: [v["id"] for v in hits]}, count
    return best


async def _detail(client: PoliteClient, board: Board, path: str, who: str) -> dict | None:
    """A posting's full record, or None: one bad posting must not cost the board."""
    try:
        data = await client.get_json(f"{board.api}{path}")
    except (httpx.HTTPError, SourceUnavailable, RobotsDisallowed) as exc:
        log.info("%s: workday detail %s failed: %s", who, path, exc)
        return None
    return data.get("jobPostingInfo") if isinstance(data, dict) else None


def _places(info: dict) -> str | None:
    country = (info.get("country") or {}).get("descriptor")
    return join_locations(info.get("location"), *(info.get("additionalLocations") or []), country)


def _wanted_detail(info: dict | None, wanted: list[str]) -> bool:
    return bool(info) and matches_location(_places(info), False, wanted)


def _posted_on(label: str | None, now: datetime | None = None) -> datetime | None:
    """The listing's relative date. "30+ Days Ago" has no lower bound, so None."""
    now = now or datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if label == "Posted Today":
        return today
    if label == "Posted Yesterday":
        return today - timedelta(days=1)
    if label and (m := POSTED_DAYS_AGO.fullmatch(label)):
        return today - timedelta(days=int(m[1]))
    return None


def _to_raw(board: Board, posting: dict, info: dict | None) -> RawJob:
    info = info or {}
    remote_type = info.get("remoteType")
    return RawJob(
        source="workday",
        # The path is the one identifier every listing row carries.
        external_id=posting["externalPath"],
        # Title and location feed content_hash, so both come from the listing,
        # which every scan reads, never from a detail that one scan fetches and
        # the next skips: that would turn one posting into a closed row and a
        # new one. "2 Locations" is uninformative but stable.
        title=posting["title"],
        location=posting.get("locationsText"),
        description=html_to_text(info.get("jobDescription")),
        url=info.get("externalUrl") or f"{board.url}{posting['externalPath']}",
        posted_at=parse_iso(info.get("startDate")) or _posted_on(posting.get("postedOn")),
        remote=(remote_type == "Remote") if remote_type else None,
    )
