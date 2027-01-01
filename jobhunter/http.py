"""A deliberately well-behaved async HTTP client.

Per-host rate limiting, robots.txt compliance, on-disk caching, and retry with
backoff. Everything that touches the network goes through here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse, urlsplit

import httpx

from .config import settings

log = logging.getLogger(__name__)

# Statuses worth trying again. Everything else in 4xx is a permanent answer.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

# However long a server asks us to wait, cap it: a Retry-After of a day is not
# something a foreground scan should honour literally.
MAX_RETRY_AFTER_SECONDS = 60.0

# Hosts where a 401/403 on robots.txt is an API gateway's default answer to an
# unrouted path, not a crawl directive.
#
# `api.ashbyhq.com` returns 401 "Unauthorized" for /robots.txt because it 401s
# everything it does not route, while /posting-api/job-board/ is a documented
# public syndication endpoint that docs/compliance.md reviewed and cleared. Left
# unhandled, the disallow-all rule below silently stops this project reading any
# Ashby board — ten of the tracked companies, including the one holding the two
# best-scoring roles.
#
# Deliberately a module constant and not a setting: exempting a host from robots
# handling should require a code change somebody reviews, never an env var. Add
# to it only alongside a written justification in docs/compliance.md, and only
# for a host whose public API terms have actually been read.
ROBOTS_EXEMPT_HOSTS = frozenset({"api.ashbyhq.com"})

# Seconds between requests for hosts that throttle well below the global rate.
# jobs.workable.com 429'd this IP after ~50 requests at 1/s on 2027-01-01 and
# stayed blocked for minutes, taking the user's own browsing down with it.
# Slower only, never faster: the global rate still applies if it is stricter.
HOST_MIN_INTERVAL: dict[str, float] = {"jobs.workable.com": 10.0}


class RobotsDisallowed(Exception):
    """Raised when robots.txt forbids the URL. Not an error to retry."""


class SourceUnavailable(Exception):
    """A source could not be fetched or parsed.

    The caller logs this into ``runs.errors`` and moves on to the next target:
    one adapter failing must never abort a whole run.
    """


@dataclass
class _HostBucket:
    """One token bucket per host so a slow site cannot be hammered.

    The lock is held across the sleep, which is what serialises same-host
    requests. Callers must acquire this *before* the global concurrency
    semaphore, or a host waiting out its rate limit would occupy a slot that a
    different, idle host could be using.
    """

    min_interval: float
    last_request: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def acquire(self) -> None:
        async with self.lock:
            wait = self.min_interval - (time.monotonic() - self.last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            self.last_request = time.monotonic()


class PoliteClient:
    """Async context manager wrapping httpx with politeness guarantees."""

    def __init__(
        self,
        *,
        requests_per_second: float | None = None,
        respect_robots: bool | None = None,
        cache_dir: Path | None = None,
        cache_ttl: int | None = None,
        max_retries: int | None = None,
        retry_backoff_base: float | None = None,
    ):
        rps = requests_per_second or settings.requests_per_second
        self._min_interval = 1.0 / rps if rps > 0 else 0.0
        self._respect_robots = settings.respect_robots if respect_robots is None else respect_robots
        self._cache_dir = cache_dir or settings.cache_dir
        self._cache_ttl = settings.cache_ttl_seconds if cache_ttl is None else cache_ttl
        self._max_retries = settings.max_retries if max_retries is None else max_retries
        self._backoff_base = (
            settings.retry_backoff_base if retry_backoff_base is None else retry_backoff_base
        )
        self._user_agent = settings.user_agent
        self._buckets: dict[str, _HostBucket] = {}
        self._robots: dict[str, RobotsRules | None] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self._sem = asyncio.Semaphore(settings.max_concurrency)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> PoliteClient:
        self._client = httpx.AsyncClient(
            timeout=settings.request_timeout,
            follow_redirects=True,
            headers={
                "User-Agent": self._user_agent,
                "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._sweep_cache()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client:
            await self._client.aclose()

    # ----------------------------- caching ------------------------------- #

    def _cache_path(self, url: str) -> Path:
        return self._cache_dir / f"{hashlib.sha256(url.encode()).hexdigest()}.json"

    def _sweep_cache(self) -> None:
        """Delete expired entries. Nothing reads them again, and without this
        the folder grew by ~550 MB a scan: 976 MB of dead files on 2026-12-17."""
        if self._cache_ttl <= 0:
            return
        cutoff = time.time() - self._cache_ttl
        for path in self._cache_dir.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:  # another client swept it first
                pass

    def _cache_read(self, url: str) -> str | None:
        if self._cache_ttl <= 0:
            return None
        path = self._cache_path(url)
        try:
            if time.time() - path.stat().st_mtime > self._cache_ttl:
                return None
            return json.loads(path.read_text())["body"]
        except (json.JSONDecodeError, KeyError, OSError):  # missing file is OSError too
            return None

    def _cache_write(self, url: str, body: str) -> None:
        if self._cache_ttl <= 0:
            return
        try:
            self._cache_path(url).write_text(json.dumps({"url": url, "body": body}))
        except OSError as exc:
            log.debug("cache write failed for %s: %s", url, exc)

    # ---------------------------- rate limit ----------------------------- #

    async def _send(self, url: str, method: str = "GET", **kwargs) -> httpx.Response:
        """Issue one request, rate-limited per host and globally capped.

        Order matters: the per-host wait happens outside the semaphore so that a
        host sleeping off its rate limit does not consume one of the concurrency
        slots the other hosts are sharing.
        """
        assert self._client is not None
        host = urlparse(url).netloc
        bucket = self._buckets.setdefault(
            host, _HostBucket(max(self._min_interval, HOST_MIN_INTERVAL.get(host, 0.0)))
        )
        await bucket.acquire()
        async with self._sem:
            return await self._client.request(method, url, **kwargs)

    # ----------------------------- robots -------------------------------- #

    async def _robots_for(self, origin: str) -> RobotsRules | None:
        """Fetch and parse an origin's robots.txt. None means no restrictions.

        Retried like any request: Workday throttles per IP across tenants, and
        on 2026-12-21 a single 429 at the start of the scan cost 17 boards the
        whole run. Only robots.txt still unreadable after the retries disallows.
        """
        for attempt in range(self._max_retries + 1):
            delay = self._backoff_base**attempt
            try:
                # Through _send: robots.txt is a network request like any other
                # and is subject to the same per-host rate limit.
                resp = await self._send(f"{origin}/robots.txt", timeout=10.0)
            except httpx.HTTPError as exc:
                why = f"unreachable ({exc})"
            else:
                if resp.status_code != 429 and resp.status_code < 500:
                    break
                why = f"answered {resp.status_code}"
                delay = self._retry_after_seconds(resp) or delay
            if attempt < self._max_retries:
                await asyncio.sleep(delay)
        else:
            # RFC 9309: robots.txt the server cannot serve means complete
            # disallow. Read as "no rules", a throttled Workday robots.txt let
            # test runs on 2026-12-09 read boards Citi and PwC disallow, and a
            # timeout under load would open every board on the host.
            log.warning("%s: robots.txt %s; not crawling it", origin, why)
            return _disallow_all()
        if resp.status_code in (401, 403):
            # An access-controlled robots.txt means the whole origin is off
            # limits, not that it is unrestricted. This is what stdlib
            # RobotFileParser.read() does and what Google's spec says, and
            # returning None here instead would have this client quietly grant
            # itself access to precisely the hosts that refused to state terms.
            if urlparse(origin).netloc in ROBOTS_EXEMPT_HOSTS:
                log.debug("%s: gateway-auth'd robots.txt, vetted public API", origin)
                return None
            return _disallow_all()
        if resp.status_code != 200:
            # Any other answer, 404 above all, means the site states no rules.
            return None
        return RobotsRules.parse(resp.text, self._user_agent)

    async def allowed(self, url: str) -> bool:
        """Would robots.txt let us fetch this URL?

        Public because an API endpoint is not always the path a site owner writes
        rules for. Workday serves every board from /wday/cxs/, which no tenant's
        robots.txt mentions, while the same file disallows individual boards by
        their public path (Citi's `/2/`, PwC's `/CRM_Experienced_Careers_Site/`).
        Checking only the URL actually requested would read those boards anyway.
        """
        if not self._respect_robots:
            return True
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        # Per-origin lock so concurrent first-hits on one host fetch robots once.
        lock = self._robots_locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin not in self._robots:
                self._robots[origin] = await self._robots_for(origin)
        rules = self._robots[origin]
        return rules is None or rules.can_fetch(url)

    # ------------------------------ retry -------------------------------- #

    @staticmethod
    def _retry_after_seconds(resp: httpx.Response) -> float | None:
        """Parse Retry-After in either form: delta-seconds or an HTTP-date."""
        raw = (resp.headers.get("Retry-After") or "").strip()
        if not raw:
            return None
        if raw.isascii() and raw.isdigit():
            return min(float(raw), MAX_RETRY_AFTER_SECONDS)
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        delta = (when - datetime.now(timezone.utc)).total_seconds()
        return min(max(delta, 0.0), MAX_RETRY_AFTER_SECONDS)

    # ------------------------------ fetch -------------------------------- #

    async def get(self, url: str, *, use_cache: bool = True, **kwargs) -> str:
        """GET a URL as text. Raises RobotsDisallowed or httpx.HTTPError."""
        return await self._request("GET", url, cache_key=url if use_cache else None, **kwargs)

    async def post_json(self, url: str, payload: dict):
        """POST a JSON body and parse the JSON reply.

        For search endpoints that only answer POST (Workday's CXS). It is still a
        read, so it gets the same robots check, rate limit, retry and cache as a
        GET; the cache key includes the body, since one URL serves every page.
        """
        body = json.dumps(payload, sort_keys=True)
        text = await self._request(
            "POST",
            url,
            cache_key=f"{url}\n{body}",
            content=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise SourceUnavailable(f"{url} did not return JSON: {exc}") from exc

    async def _request(self, method: str, url: str, *, cache_key: str | None, **kwargs) -> str:
        if cache_key and (cached := self._cache_read(cache_key)) is not None:
            log.debug("cache hit %s", url)
            return cached

        if not await self.allowed(url):
            raise RobotsDisallowed(url)

        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._send(url, method, **kwargs)
            except httpx.HTTPError as exc:
                last_exc = exc
            else:
                if resp.status_code == 200:
                    if cache_key:
                        self._cache_write(cache_key, resp.text)
                    return resp.text
                if resp.status_code in RETRYABLE_STATUS:
                    last_exc = httpx.HTTPStatusError(
                        f"{resp.status_code} for {url}", request=resp.request, response=resp
                    )
                    # Honour Retry-After when the server bothers to send one, in
                    # preference to our own backoff schedule.
                    if (delay := self._retry_after_seconds(resp)) is not None:
                        if attempt < self._max_retries:
                            await asyncio.sleep(delay)
                        continue
                else:
                    # 4xx other than 429: retrying will not help.
                    resp.raise_for_status()
                    return resp.text

            if attempt < self._max_retries:
                await asyncio.sleep(self._backoff_base**attempt)

        assert last_exc is not None
        raise last_exc

    async def get_json(self, url: str, **kwargs):
        """GET a URL and parse it as JSON. Raises SourceUnavailable on garbage."""
        body = await self.get(url, **kwargs)
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise SourceUnavailable(f"{url} did not return JSON: {exc}") from exc


class RobotsRules:
    """The robots.txt rules that apply to us, matched per RFC 9309.

    Replaces stdlib ``RobotFileParser``, which reads ``*`` and ``$`` as literal
    characters. It ignored rules like ``Disallow: /*?sort=``, so we fetched what
    a site had disallowed, and refused what ``Allow: /*/careersmarketplace``
    permits (Kyndryl's board, 2026-12-21). It also took the first matching rule,
    where RFC 9309 takes the longest, with Allow winning a tie.
    """

    def __init__(self, rules: list[tuple[str, bool]]):
        self._rules = [(len(path), allow, _rule_regex(path)) for path, allow in rules]

    @classmethod
    def parse(cls, text: str, user_agent: str) -> RobotsRules:
        """Keep the group naming our product token, else the ``*`` group.

        Groups naming the same agent merge (RFC 9309 2.2.1). A group with no
        rules still counts as ours, so an empty one is "allow all", not "*".
        """
        ours = _product_token(user_agent)
        groups: dict[str, list[tuple[str, bool]]] = {}
        agents: list[str] = []
        in_rules = False
        for line in text.lstrip("\ufeff").splitlines():
            key, _, value = line.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if in_rules:
                    agents, in_rules = [], False
                agents.append(_product_token(value))
                groups.setdefault(agents[-1], [])
            elif key in ("allow", "disallow") and agents:
                in_rules = True
                if value:  # an empty Disallow allows everything
                    for agent in agents:
                        groups[agent].append((value, key == "allow"))
        return cls(groups.get(ours, groups.get("*", [])))

    def can_fetch(self, url: str) -> bool:
        parts = urlsplit(url)
        path = unquote(parts.path or "/") + (f"?{unquote(parts.query)}" if parts.query else "")
        best = (-1, True)  # no matching rule: allowed
        for length, allow, regex in self._rules:
            if (length, allow) > best and regex.match(path):
                best = (length, allow)
        return best[1]


def _product_token(user_agent: str) -> str:
    return user_agent.split("/", 1)[0].strip().lower()


def _rule_regex(path: str) -> re.Pattern[str]:
    """``*`` matches any run of characters; a trailing ``$`` anchors the end."""
    anchored = path.endswith("$")
    body = unquote(path[:-1] if anchored else path)
    return re.compile(".*".join(map(re.escape, body.split("*"))) + (r"\Z" if anchored else ""))


def _disallow_all() -> RobotsRules:
    return RobotsRules([("/", False)])
