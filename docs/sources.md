# Job Source Reference

Endpoints, response shapes, and field mappings for each supported source.

> **Verify before you parse.** These shapes come from documentation that drifts. Fetch one live
> response, save it to `tests/fixtures/`, diff it against what's below, and trust the live
> response. Correct this doc when they disagree.

---

## The adapter contract

Every source implements the same protocol. Adding a new ATS should be ~40 lines.

```python
class JobSource(Protocol):
    name: str  # the `ats:` value that selects it; registry.resolve looks it up

    async def fetch(self, client: PoliteClient, target: Target) -> list[RawJob]: ...
```

Register the instance in `sources/registry.py`'s `ADAPTERS`. An adapter that spends one request
per description uses `base.DetailBudget` for the cap, the already-described skip and the titles
not worth a request.

Rules for all adapters:

- Return `RawJob` objects. Never touch the DB, never normalize titles — `db.upsert_job` owns that.
- Take `PoliteClient` as a parameter. Never construct your own HTTP client.
- Raise `SourceUnavailable` on a failure the caller should log and skip past.
- Strip HTML from descriptions into plain text before returning. Descriptions feed both the
  scorer and the contact scraper, and both want text.
- Absolute URLs only. Resolve relative hrefs against the page you found them on.

`RawJob` fields: `source`, `external_id`, `title`, `location`, `description`, `url`,
`posted_at`, `company_name`.

---

## Greenhouse

Public, stable, no auth, no rate limit published (still go through `PoliteClient`).

```
GET https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs?content=true
```

`content=true` inlines the full description and saves you N extra requests. Without it you'd
need `GET /v1/boards/{token}/jobs/{id}` per job.

```json
{
  "jobs": [{
    "id": 4567890,
    "internal_job_id": 1234567,
    "title": "Senior Backend Engineer",
    "updated_at": "2026-07-14T09:12:33-04:00",
    "first_published": "2026-03-06T04:36:13-05:00",
    "requisition_id": "R-482",
    "company_name": "Acme",
    "location": { "name": "Berlin, Germany" },
    "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/4567890",
    "content": "&lt;p&gt;We are looking for...&lt;/p&gt;",
    "departments": [{ "id": 22, "name": "Engineering" }],
    "offices":     [{ "id": 11, "name": "Berlin", "location": "Berlin, Germany" }],
    "metadata": [{ "id": 1, "name": "Requisition Type", "value": "FTE - Regular" }],
    "data_compliance": [{ "type": "gdpr", "requires_consent": false }],
    "employment": "employment_required",
    "language": "en",
    "application_deadline": null
  }],
  "meta": { "total": 42 }
}
```

| RawJob | Source |
|---|---|
| `external_id` | `str(id)` |
| `title` | `title` |
| `location` | `location.name` |
| `description` | `content` — **HTML-entity-escaped**, so `html.unescape()` *then* strip tags |
| `url` | `absolute_url` |
| `posted_at` | `first_published`, falling back to `updated_at` |
| `company_name` | `company_name` |

**Gotchas.** The double-encoded `content` is the classic mistake — unescape before parsing.
Board tokens are the slug in `job-boards.greenhouse.io/{token}`; older boards use
`boards.greenhouse.io/{token}`.

**`first_published` is the field you want for `posted_at`** — verified present on 69/69 jobs of a
live board (2026-07). An earlier version of this doc said to use `updated_at` and warned it was
last-update rather than first-post; that warning is still true of `updated_at`, but
`first_published` makes it moot. Keep `updated_at` only as a fallback.

`location.name` is free text a recruiter typed, and **one board mixes spellings of the same city**
— PhonePe's live board returns both `"Bangalore"` and `"Bengaluru"`. Any location matching has to
alias these or it will silently drop half the postings in a city. `offices[].location` is coarser
(`"Karnataka, India"`) and often `null`, so it is a poor substitute.

---

## Lever

```
GET https://api.lever.co/v0/postings/{company}?mode=json
```

Returns a bare JSON **array**, not an object. Optional filters: `&location=`, `&team=`,
`&commitment=`, `&department=`, `&group=team` (changes shape to grouped — don't use it).

```json
[{
  "id": "a1b2c3d4-0000-4444-8888-abcdef123456",
  "text": "Senior Backend Engineer",
  "categories": {
    "commitment": "Full-time",
    "department": "Engineering",
    "location": "Berlin",
    "team": "Platform",
    "allLocations": ["Berlin", "Remote - EU"]
  },
  "description": "<p>About the role</p>",
  "descriptionPlain": "About the role",
  "lists": [{ "text": "Requirements", "content": "<li>5+ years</li>" }],
  "additional": "<p>Benefits</p>",
  "additionalPlain": "Benefits",
  "opening": "",
  "openingPlain": "",
  "descriptionBody": "<div>About the role</div>",
  "descriptionBodyPlain": "About the role",
  "country": "IN",
  "hostedUrl": "https://jobs.lever.co/acme/a1b2c3d4",
  "applyUrl": "https://jobs.lever.co/acme/a1b2c3d4/apply",
  "createdAt": 1751030400000,
  "workplaceType": "remote"
}]
```

| RawJob | Source |
|---|---|
| `external_id` | `id` |
| `title` | `text` — **not** `title` |
| `location` | `categories.location` |
| `description` | `descriptionPlain` + each `lists[].text`/`content` + `additionalPlain` |
| `url` | `hostedUrl` |
| `posted_at` | `createdAt` — **epoch milliseconds**, divide by 1000 |

**Gotchas.** `descriptionPlain` alone omits the requirements — they live in `lists[]`, and
requirements are exactly what the scorer needs. Concatenate all three parts.
`workplaceType == "remote"` is a more reliable remote signal than string-matching the location —
but **compare case-insensitively**: a live board returns lowercase `"onsite"` / `"hybrid"`, while
Ashby returns CamelCase `"OnSite"` for the same concept.

Undocumented fields present on a live board (2026-07), none of them needed but worth knowing so
they are not mistaken for the real ones: `descriptionBody` / `descriptionBodyPlain` (the body
without the opening paragraph — `descriptionPlain` already includes it), `opening` /
`openingPlain` (empty on all 49 postings checked), and `country` (ISO-2, e.g. `"IN"`).
`categories.allLocations` was present on 49/49, formatted as `["Bangalore, Karnataka"]` — note
this is a *different* spelling of the city than `categories.location` may use.

---

## Ashby

```
GET https://api.ashbyhq.com/posting-api/job-board/{job_board_name}?includeCompensation=true
```

```json
{
  "apiVersion": "1",
  "jobs": [{
    "id": "8f7e6d5c-1111-2222-3333-444455556666",
    "title": "Senior Backend Engineer",
    "department": "Engineering",
    "team": "Platform",
    "employmentType": "FullTime",
    "location": "Berlin, Germany",
    "secondaryLocations": [{
      "location": "Remote - EU",
      "address": { "postalAddress": {
        "addressLocality": "Munich", "addressRegion": "Bayern", "addressCountry": "Germany" } }
    }],
    "address": { "postalAddress": {
      "addressLocality": "Berlin", "addressRegion": "Berlin", "addressCountry": "Germany" } },
    "publishedAt": "2026-07-01T12:00:00.000Z",
    "isListed": true,
    "isRemote": false,
    "workplaceType": "OnSite",
    "shouldDisplayCompensationOnJobPostings": false,
    "descriptionHtml": "<p>...</p>",
    "descriptionPlain": "...",
    "jobUrl": "https://jobs.ashbyhq.com/acme/8f7e6d5c",
    "applyUrl": "https://jobs.ashbyhq.com/acme/8f7e6d5c/application",
    "compensation": { "compensationTierSummary": "€80K – €110K" }
  }]
}
```

| RawJob | Source |
|---|---|
| `external_id` | `id` |
| `title` | `title` |
| `location` | `location`, plus `secondaryLocations[].location` joined |
| `description` | `descriptionPlain` |
| `url` | `jobUrl` |
| `posted_at` | `publishedAt` |

**Gotchas.** **Filter out `isListed == false`** — those are unlisted/internal postings that
should not surface. On a live board (2026-07) every posting came back `isListed: true`, so the
public endpoint appears to filter already — keep the check anyway, since relying on an
undocumented server-side filter to protect against surfacing internal postings is not a trade
worth making.

`isRemote` is authoritative; prefer it over keyword detection. `workplaceType` is CamelCase here
(`"OnSite"`) where Lever uses lowercase — compare case-insensitively if you use it at all.

`secondaryLocations` entries are **richer than a bare `{location}`**: each also carries an
`address.postalAddress`. Only 3/63 postings on the live board had any, so this is easy to get
wrong from a small sample. The posting also has a top-level `address.postalAddress` with
`addressLocality` / `addressRegion` / `addressCountry`, which is structured where `location` is
free text — useful if you ever need to normalise cities properly.

---

## Workable

```
GET https://apply.workable.com/api/v1/widget/accounts/{subdomain}?details=true
```

```json
{
  "name": "Acme",
  "description": "...",
  "jobs": [{
    "id": "ABC123DEF4",
    "title": "Senior Backend Engineer",
    "shortcode": "ABC123DEF4",
    "code": "R-482",
    "employment_type": "Full-time",
    "telecommuting": true,
    "department": "Engineering",
    "url": "https://apply.workable.com/acme/j/ABC123DEF4",
    "shortlink": "https://acme.workable.com/j/ABC123DEF4",
    "application_url": "https://apply.workable.com/acme/j/ABC123DEF4/apply",
    "published_on": "2026-07-01",
    "created_at": "2026-07-01",
    "country": "Germany", "city": "Berlin", "state": null,
    "description": "<p>...</p>",
    "requirements": "<ul><li>5+ years</li></ul>",
    "benefits": "<p>...</p>"
  }]
}
```

| RawJob | Source |
|---|---|
| `external_id` | `shortcode` |
| `title` | `title` |
| `location` | join non-null `city`, `state`, `country` |
| `description` | `description` + `requirements` + `benefits`, tags stripped |
| `url` | `url` |
| `posted_at` | `published_on` (date only, no time) |

**Gotchas.** `telecommuting` is the remote flag. Without `?details=true` the description fields
are absent entirely. Some accounts only respond on the v3 endpoint —
`POST https://apply.workable.com/api/v3/accounts/{subdomain}/jobs` with `{}` as the body — so
fall back to it on a 404.

**Verified against a live account (2026-07-31), and the shape above is optimistic:**

- **There is no `id` field.** `shortcode` is the only identifier, which is what `external_id`
  maps to anyway — but do not reach for `job["id"]`, it raises `KeyError`.
- **`requirements` and `benefits` were absent**, with only `description` present, even with
  `?details=true`. Treat all three as optional and concatenate whichever exist, or a missing key
  takes the adapter down.
- Undocumented but present and useful: **`experience`** (a free seniority signal such as
  `"Mid-Senior level"`, like SmartRecruiters' `experienceLevel` — prefer it over parsing the
  title), plus `education`, `function`, `industry`, and a structured
  `locations: [{country, countryCode, city, region, ...}]` array alongside the flat
  `city`/`state`/`country` fields.
- Account subdomains are hard to guess: 12 of 25 plausible slugs 404'd and 13 returned
  `{"name": ..., "description": ..., "jobs": []}` — a valid account with nothing open. An empty
  `jobs` array is not an error, so do not treat it as one.

---

## SmartRecruiters — NOT USABLE, robots.txt disallows it

> **Do not build this adapter.** Checked 2026-07-31: `api.smartrecruiters.com/robots.txt` is
>
> ```
> User-agent: LinkedInBot
> Allow: /v1/companies/
>
> User-agent: *
> Disallow: /
> ```
>
> The postings API is disallowed for every user-agent except LinkedInBot. With
> `respect_robots=True` — which `docs/compliance.md` requires and which nothing in this codebase
> may switch off — every request raises `RobotsDisallowed`. All 25 candidate companies probed
> failed on the robots check alone, before a single request was issued.
>
> Claiming to be LinkedInBot to collect the `Allow` is exactly the User-Agent spoofing that
> `docs/compliance.md` prohibits, and it would convert a technical measure into a circumvented
> one — the worst version of this argument to have to make. There is no compliant path here.
>
> The endpoint documentation below is retained only so nobody rediscovers it and assumes it was
> an oversight.

Two calls: a paginated list, then a detail fetch per posting for the description.

```
GET https://api.smartrecruiters.com/v1/companies/{company_id}/postings?limit=100&offset=0
GET https://api.smartrecruiters.com/v1/companies/{company_id}/postings/{posting_id}
```

```json
{
  "offset": 0, "limit": 100, "totalFound": 137,
  "content": [{
    "id": "743999900000123",
    "name": "Senior Backend Engineer",
    "uuid": "aaaa-bbbb",
    "refNumber": "REF-1",
    "company": { "identifier": "Acme", "name": "Acme" },
    "location": { "city": "Berlin", "region": "BE", "country": "de", "remote": false },
    "department": { "label": "Engineering" },
    "typeOfEmployment": { "label": "Full-time" },
    "experienceLevel": { "id": "senior_professional", "label": "Senior" },
    "releasedDate": "2026-07-01T10:00:00.000Z",
    "ref": "https://api.smartrecruiters.com/v1/companies/Acme/postings/743999900000123"
  }]
}
```

Detail response adds `jobAd.sections.{companyDescription,jobDescription,qualifications,additionalInformation}.text`
(HTML) and `applyUrl`.

| RawJob | Source |
|---|---|
| `external_id` | `id` |
| `title` | `name` — **not** `title` |
| `location` | `location.city`/`region`/`country` |
| `description` | detail: concatenate `jobAd.sections.*.text` |
| `url` | `https://jobs.smartrecruiters.com/{company_id}/{id}` |
| `posted_at` | `releasedDate` |

**Gotchas.** Paginate on `totalFound` vs `offset + limit`; `limit` caps at 100.
`experienceLevel.label` is a free seniority signal — use it instead of parsing the title.
Detail fetches multiply your request count by the posting count, so let the cache do its job
and only refetch details for jobs that are new.

---

## Dover — NOT USABLE, robots.txt disallows it

> **Do not build this adapter.** Checked 2026-10-07: `app.dover.com/robots.txt` reads
>
> ```
> User-agent: *
> Disallow: /api/
> ```
>
> and `/api/` is where every piece of posting data lives. The careers pages themselves
> (`/jobs/{company}`, `/apply/{company}/{uuid}`) are allowed but are an empty React shell — the
> served HTML says "You need to enable JavaScript" and nothing else. A headless browser does not
> get round this: rendering the page fetches the same disallowed `/api/` URLs, which makes it the
> same request with more steps.
>
> The sitemaps (`/feed/careers_sitemap`, `/feed/jobs_sitemap`) *are* crawlable — 2,943 boards and
> 9,505 posting URLs at the time of checking — but each entry is a URL and a `lastmod`, with no
> title, location or description. Nothing the scorer could rank.
>
> The compliant route already exists: FreeHire indexes Dover itself, and its postings arrive as
> `source = "freehire:dover"`. `careers_page.fingerprint` recognises Dover links so `resolve`
> reports "uses dover, no adapter" instead of "no fingerprint".

---

## Workday, Oracle, SuccessFactors, Zoho Recruit

Added 2026-11-13, after FreeHire showed where India postings actually sit (see the FreeHire
section). These four are addressed by **board URL**, in `ats_token` or `careers_url`, not by a
slug. Each was checked live with our honest User-Agent before its parser was written; fixtures are
trimmed captures.

Three of them list postings without descriptions, so each description costs one more request.
At one request per second per host, a 1,779-posting Workday board would take half an hour. Two
controls keep that bounded, both under the target's `search:`:

- `locations` — fetch details only for postings whose listed location could pass the scorer's
  gate. **Defaults to `profile.yaml`'s `locations`** (`run_scan` injects it), which is exactly
  the gate, so it drops nothing that could score. Note `matches_location(..., ["India"])` does
  not match a bare "Bangalore": list the cities too, as the shipped profile does.
- `exclude_titles` — skip the description of a posting whose title contains one of these words.
  **Defaults to `profile.yaml`'s `exclude_keywords`**: the scorer zeroes those on title alone, so
  their descriptions are never read. The posting itself is still returned.
- `max_details` (default 50) — past it, postings are still returned, without a description.
- `described` — set by `run_scan`, never by hand: the external ids of this company's open
  postings that already have a stored description. They are skipped, so the budget goes to
  postings that have none and a big board fills in over a few scans. Nothing is lost, since
  `upsert_job` keeps a stored description when a later fetch brings none.
- Title and location always come from the listing (SuccessFactors: the tile's title and the
  search place that found it), never from the detail. Both feed `content_hash`, and a detail one
  scan fetches and the next skips would otherwise split one posting into a closed row and a new one.
  Leaving them out would make stale-closing mark live jobs closed.

| ATS | Listing | Detail | Notes |
|---|---|---|---|
| workday | `POST https://<tenant>.wdN.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs` `{"appliedFacets":{},"limit":20,"offset":N,"searchText":""}` | `GET …/wday/cxs/<tenant>/<site><externalPath>` → `jobPostingInfo` | `limit` max 20. Only the first page reports `total`. Some tenants replay page one past offset 2000, so a page with nothing new ends the walk. The first page's `facets` (a location facet, sometimes nested in a group, named `locations`, `locationCountry` or similar) give ids for `appliedFacets`: `{"locations": [id, …]}` ORs the values, so the walk lists only wanted places. Checked 2026-12-13: RTX 183 pages → 4, Micron 150 → 18; Hitachi, capped at 2,000 unfiltered, gave 498 India postings never seen before. "N Locations" in the listing names no place: the detail decides. `startDate` is the post date; the listing only has "Posted 5 Days Ago". |
| oracle | `GET https://<host>/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations,locationsFacet&finder=findReqs;siteNumber=<site>,facetsList=LOCATIONS,limit=25,sortBy=POSTING_DATES_DESC,offset=N[,selectedLocationsFacet=<id>;<id>]` | `…/recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id="<id>",siteNumber=<site>` | Without `expand` the list is empty. `locationsFacet` lists only the ten largest locations (`Id`, `Name`, `TotalCount`); `selectedLocationsFacet` ORs its ids (checked 2026-12-13: India 483 + United States 1,513 → 1,996). Description is three fields: `ExternalDescriptionStr`, `ExternalResponsibilitiesStr`, `ExternalQualificationsStr`. |
| successfactors | `GET <origin>/tile-search-results/?q=&locationsearch=<place>&startrow=N` (HTML) | the posting page; schema.org microdata (`itemprop="title"`, `description`, `streetAddress`, `datePosted`) | Location filtering is **server-side**, one search per place; "Remote" is never searched (it returns remote roles worldwide). Page size varies by tenant, so `startrow` advances by tiles returned. |
| zoho_recruit | `GET <origin>/jobs/Careers` | none | Every record, description included, is JSON in a hidden `<input>`. Skip `Publish: false`. robots.txt allows `/jobs/` and disallows the rest. |

**robots.txt and Workday.** No tenant's robots.txt mentions `/wday/cxs/`, but many disallow
individual boards by their public path: Citi `Disallow: /2/`, PwC `/CRM_Experienced_Careers_Site/`,
Caterpillar `/CaterpillarCareers/`. The adapter checks `https://<host>/<site>/` (trailing slash:
`Disallow: /2/` does not cover `/2`) before touching the API, and refuses if it is disallowed.

**Oracle WAFs.** Some tenants refuse identified bots at the edge: `jpmc.fa.oraclecloud.com`
answers our User-Agent with "W4S-402: Blocked by WAF4SaaS", robots.txt included, which PoliteClient
reads as disallow-all. That is the right outcome; there is no compliant way around it.

### Keka — blocked by how we read robots.txt, not by Keka

Every tenant serves `User-agent: * / Disallow: / / Allow: /careers`. Keka's intent is plainly to
allow `/careers`, and the API its page loads (`/careers/api/embedjobs/default/active/<id>`) is
under it. RFC 9309 says the longest match wins, which would allow it; stdlib `RobotFileParser`
takes the first match, which disallows everything, and `http.py` deliberately keeps that stricter
reading. Supporting Keka means deciding to change that, not writing an adapter.

## Generic careers page crawler

The fallback when a company isn't on a supported ATS, and the way you discover which ATS they
*are* on.

**Step 1 — Fingerprint.** Fetch `careers_url` and look for these markers in the HTML (links,
iframe `src`, inline script config). If one hits, hand off to the real adapter with the token
extracted from the URL — always better than scraping.

| Marker in HTML | ATS | Token location |
|---|---|---|
| `boards.greenhouse.io`, `job-boards.greenhouse.io`, `grnhse` | greenhouse | path segment after host |
| `jobs.lever.co` | lever | first path segment |
| `jobs.ashbyhq.com` | ashby | first path segment |
| `apply.workable.com`, `*.workable.com` | workable | subdomain or path |
| `jobs.smartrecruiters.com`, `careers.smartrecruiters.com` | smartrecruiters | first path segment |
| `*.recruitee.com` | recruitee | subdomain |
| `*.jobs.personio.de`, `.personio.com` | personio | subdomain (XML feed at `/xml`) |
| `*.teamtailor.com` | teamtailor | subdomain |
| `*.bamboohr.com/careers` | bamboohr | subdomain |
| `*.wdN.myworkdayjobs.com/<site>` | workday | the board URL is the token |
| `*.oraclecloud.com/hcmUI/CandidateExperience/<lang>/sites/<site>` | oracle | the board URL is the token |
| `rmkcdn.successfactors.com` (the page's own CDN) | successfactors | none: the careers URL is the board |
| `app.dover.com/jobs/…`, `app.dover.com/apply/…` | dover | first path segment — *not usable, see below* |
| `*.darwinbox.in`, `*.darwinbox.com` | darwinbox | subdomain — *see below* |
| `*.zohorecruit.<tld>` | zoho_recruit | the tenant origin is the token |
| `*.keka.com`, `*.freshteam.com` | keka / freshteam | subdomain — no adapter (Keka: see below) |

Every unsupported fingerprint is reported: `resolve` tallies them ("missing adapters would unlock", also in
`unresolved-companies.md`) and `scan` records "uses X, which has no adapter" in `runs.errors`. That tally
is the backlog of which adapter to write next.

### Darwinbox — NOT USABLE, the application is withheld from identified bots

**Do not build this adapter.** Darwinbox looked like the highest-value missing adapter for an
India-focused watchlist — 5 of the 11 unsupported companies are on it (Rapido, MyGate,
LeadSquared, Ninjacart, Tessolve) and it is ubiquitous in Indian tech. It is still out of reach.

Checked 2026-08-17 against `https://rapido.darwinbox.in/ms/candidate/careers`, varying **only** the
`User-Agent`:

| User-Agent | Response |
|---|---|
| `curl/8.x` | 887 bytes, **0 `<script>` tags** |
| *(empty)* | 1,901 bytes, 7 `<script>` tags |
| Chrome | 2,254 bytes, 7 `<script>` tags |
| `JobHunterBot/0.1 (+about-this-bot)` | **887 bytes, 0 `<script>` tags** |

The 887-byte response is an Open Graph stub for link previews: no job data and nothing to render.
The server hands the real application only to clients that do **not** identify as a bot, so
reaching the postings requires either concealing our identity or claiming to be a browser. The
compliance rules forbid both, and the "identify honestly" requirement is not one this project gets
to suspend when it is inconvenient.

Playwright does not rescue it. Given our honest User-Agent it receives the same scriptless stub and
has nothing to render; given Chromium's default User-Agent it *is* the impersonation. The browser
build additionally loads Cloudflare Turnstile — a CAPTCHA, which `docs/compliance.md` rules out
separately.

There is no compliant path here, the same conclusion as SmartRecruiters by a different mechanism.
Other findings, recorded so nobody re-derives them: there is no `robots.txt` (`/robots.txt` 302s to
`/user/login`); every `/ms/candidate/*` path returns the same catch-all stub so the XHR endpoint
cannot be guessed; and the official API (`api-docs.darwinbox.com`, "Fetch Job List V3") is the HRMS
admin API behind Basic auth plus a per-tenant `api_key`.

Apply through these companies' own careers pages instead.

### Harvesting board tokens — `jobhunter harvest`

Guessing board tokens from company names hit ~9%. Published token lists do better. `harvest` reads
flat JSON arrays of tokens from `data/<ats>_companies.json`, probes each board once, and keeps the
companies with India-located openings.

It deliberately does **not** reuse `JobSource.fetch`. The adapters request full descriptions
(`?content=true` on Greenhouse), which is 4.36 MB versus 358 KB for a board the size of Stripe's —
across 8,333 tokens, ~36 GB versus ~3 GB. The listing endpoints carry everything harvesting needs:

| ATS | Listing endpoint | Company name in response? |
|---|---|---|
| greenhouse | `/v1/boards/{token}/jobs` | yes, `company_name` |
| lever | `/v0/postings/{token}?mode=json` | no — derived from the token |
| ashby | `/posting-api/job-board/{token}` | no — derived from the token |

India-reachability is decided by `matching.scorer.matches_location`, shared with scoring rather than
reimplemented: a second location matcher is what let "USA | Remote" into the shortlist.

The sweep is resumable through `.harvest-state.jsonl` because it runs for hours and will be
interrupted. Token lists come from
[Feashliaa/job-board-aggregator](https://github.com/Feashliaa/job-board-aggregator), whose `data/`
directory is **CC BY-NC 4.0** — fine to use locally, not ours to redistribute, so `data/` is
gitignored.

**`--from-hn`** takes its tokens from Hacker News job posts instead, which only YC companies can
make — the compliant way to follow new YC startups, since ycombinator.com's terms forbid scraping
(see `docs/compliance.md`). It reads `/v0/jobstories.json` and each `/v0/item/{id}.json` from the
official API, takes the company from the title (text before `(YC …)` or `is hiring`), and runs the
post's careers URL through `resolve` as a dry run. The resulting tokens go through the same India
probe, so a US-only startup is not added. On 2027-01-01: 28 posts, 8 boards, none hiring in India —
expect it to add a company rarely, and run it now and then rather than on every scan.

**Step 2 — Detect SPA shells.** Compute the text-to-markup ratio. Under ~5% text, or fewer than
~200 characters of visible text on a page that should list jobs, means client-side rendering.
Retry with Playwright if the `spa` extra is installed; otherwise record
`SourceUnavailable("spa")` and move on.

**Step 3 — Extract.** In priority order:

1. **JSON-LD.** Look for `<script type="application/ld+json">` with `@type: JobPosting`. This is
   a schema.org standard many careers pages emit, and it gives you `title`, `datePosted`,
   `jobLocation`, `description`, `hiringOrganization` cleanly. Always try this first.
2. **Repeated-structure heuristic.** Find the container holding the most sibling elements whose
   links match `/job|career|position|opening|vacanc/i`. Treat each sibling as a posting; take
   link text as title and look for a nearby location string.
3. **Link harvest.** Collect anchors matching a job-URL pattern, then fetch each and parse the
   detail page. Cap at ~50 links per company to avoid crawling an entire site.

Every extraction path must set `external_id` to a stable value — the URL path is fine.
Non-deterministic IDs break dedup across runs.

---

## Adding a new ATS

1. Find the public JSON endpoint. Most ATSs have an undocumented one powering their own widget —
   open a customer's board with DevTools Network open and watch what it calls.
2. Save a real response to `tests/fixtures/{ats}.json`.
3. Write the adapter, mapping to `RawJob`.
4. Write a parser test against the fixture asserting field-by-field. No network in tests.
5. Add the fingerprint marker to the table above.


## FreeHire — one search across ~300 ATSs

Added 2026-09-01. Every other source here reads one company's board; this reads a catalogue,
which is the only reason it earns a place. Measured that day on
`category=ml_ai&countries=in&posted_within_days=21`: of 645 India ML postings, **204 (31%) sat on
Greenhouse, Lever, Ashby or Workable and 441 did not** — they were on Workday (135), Oracle (35),
SmartRecruiters (34), Zoho Recruit (20), Freshteam, Phenom, Trakstar and JazzHR. Those are the
systems Indian SMBs actually use, and every one of them is either undocumented or, in the
Darwinbox and SmartRecruiters cases above, closed to identified bots. Reading the aggregate wins
that fight once instead of once per vendor.

Compliance is the cleanest of any source in this project — see `docs/compliance.md`. The API is
unauthenticated, the rate budget is published, and `robots.txt` asks callers to use it rather than
scrape the HTML.

```
GET https://freehire.me/api/v1/jobs/search?category=ml_ai&countries=in&posted_within_days=30&limit=100&offset=0
-> {"data": [...], "meta": {"limit", "offset", "total", "ignored_params"}}
```

| Field | Maps to |
|---|---|
| `title`, `company`, `location` (or `cities`) | `title`, `company_name`, `location` |
| `url`, else `apply_url` | `url` — **strip `utm_source=freehire.me`** so the link is the employer's own. Since 2026-11-30 the API leaves `url` empty; `apply_url` is a redirect through `/api/v1/go/`, stored for a person to click and never fetched (robots.txt disallows it) |
| `description` | HTML; run through `html_to_text` |
| `source` | recorded as `freehire:<ats>` so provenance names where the posting really lives |
| `posted_at` / `created_at` / `reality.fake_freshness` | see below |
| `enrichment.seniority`, `enrichment.work_mode` | `seniority_hint`, `remote` |

**The trap: an unknown filter is ignored, not refused.** Verified live —
`categories=ml_ai` (plural) returns **22,233** rows, the entire India catalogue, while
`category=ml_ai` (singular) returns **202**. Both are HTTP 200 and both look like a real result.
The adapter therefore validates parameter names against `KNOWN_PARAMS` before sending *and* checks
`meta.ignored_params` on every response, warning loudly on either. Always read filter values from
`/api/v1/jobs/facets` rather than inventing them.

**Paging.** The API never serves past `offset + limit = 10,000`, so a search with more results
than that is cut off however many pages are asked for. Split it instead: on 2026-12-25 the five
India ML/data categories together had 13,165 results, but the largest alone had 4,120, so one
target per category reads all of them. Pages are not always full: one came back with 99 rows
because a posting closed between requests, with 1,500 results still to go. So `meta.total`
decides when the search has ended, not the size of a page.

**Reposts.** FreeHire re-stamps `posted_at` when a company reposts and flags it in
`reality.fake_freshness`. Trusting the refreshed date would make a months-old listing look like it
appeared today and silently defeat `--posted-within`, so a flagged row falls back to `created_at`.

**Aggregator rows.** Rows whose `source` starts with `whatjobs` are affiliate redirects carrying
`utm_campaign=publisher`, not the employer's posting, and are dropped.

Dedup is free: `compute_hash` excludes source and external_id, so a Greenhouse posting seen both
directly and through FreeHire collapses to one row.

## Workable job search — every Workable employer, one query

`sources/workable_search.py`, `ats: workable_search`. The per-account adapter above needs a
subdomain, and `jobs.workable.com` never shows one (not in the listing, the job page or the company
page), so this reads the search as a catalogue, like FreeHire.

```
GET https://jobs.workable.com/api/v1/jobs?location=Bengaluru%2C+India&query=data+scientist
GET ...&pageToken={nextPageToken}
```

```json
{
  "totalSize": 12,
  "nextPageToken": "eyJ...",
  "jobs": [{
    "id": "667ba034-…", "title": "Technical Lead - Data Science & AI",
    "description": "<h3>…", "requirementsSection": "<p>…",
    "url": "https://jobs.workable.com/view/dDZvCSgwAi8V6QiGjvqdxa/…",
    "locations": ["Bengaluru, Karnataka, India"], "workplace": "hybrid",
    "created": "2026-12-18T05:44:34.771Z",
    "company": {"title": "Euromonitor", "url": "https://jobs.workable.com/company/…"}
  }]
}
```

Twenty jobs a page; paging ends when `nextPageToken` is absent. `location`, `query` and `workplace`
(`remote`, `hybrid`, `on_site`; India remote was 888 of 3,626 on 2027-01-02) are the known
filters; the endpoint ignores anything else, `remote=true` included, and answers unfiltered. Description and
requirements are joined, because the years of experience usually sit in the latter.

**Throttling.** Reading all 818 Bengaluru jobs (41 pages) at 1/s got the IP a 429 that lasted
minutes, on 2027-01-01. Hence the 10 s gap in `http.HOST_MIN_INTERVAL`, the 3-page default cap,
and one target per keyword rather than one per city.
