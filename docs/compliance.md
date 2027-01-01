# Compliance Guardrails

Not legal advice — I'm not a lawyer, and you should get one if this ever goes beyond personal
use. What follows is the set of engineering constraints that keep a personal job-search tool on
the defensible side of the line, and the reasoning behind each.

The distinction that matters: **this is a research assistant that surfaces openings and one right
person to contact, not a lead-generation scraper.** Every rule below follows from that. A tool
that harvests thousands of personal emails to blast is a different product with a different legal
profile, and the code should make that hard to build by accident.

---

## Site terms of service

| Source | Status | Why |
|---|---|---|
| Greenhouse, Lever, Ashby, Workable public board APIs | **Use freely** | These are public endpoints that exist to syndicate job listings. Publishing them widely is the point. Verified 2026-07-31: none of these hosts disallow their board API in `robots.txt`. |
| SmartRecruiters postings API | **Do not use** | Listed as usable in an earlier version of this table; that was wrong. `api.smartrecruiters.com/robots.txt` is `Disallow: /` for `*`, with `Allow: /v1/companies/` granted **only to LinkedInBot**. Being public is not the same as being crawlable, and the site owner's directives decide. Presenting ourselves as LinkedInBot to obtain that Allow is prohibited below. See `docs/sources.md`. |
| Dover (`app.dover.com`) | **Do not use** | `robots.txt` is `Disallow: /api/` for `*`, and the careers pages are a client-rendered shell that loads everything from `/api/`. Rendering them in a headless browser issues the same disallowed requests. Dover postings reach us compliantly through FreeHire. Verified 2026-10-07. See `docs/sources.md`. |
| Company careers pages | **Use, respecting robots.txt** | Public pages a company wants indexed. Honour their crawl directives. |
| LinkedIn, Indeed, Glassdoor, ZipRecruiter | **Do not scrape** | ToS explicitly prohibit automated collection, and they enforce it. `hiQ v. LinkedIn` established that scraping public data isn't a *CFAA* violation, but it left breach-of-contract and state-law claims alive — and they'll block you long before any of that matters. Use their official APIs or paid partners if you need this data. |
| FreeHire (`freehire.me`) public JSON API | **Use freely** | `robots.txt` explicitly asks bots to read the API instead of the pages, and requests a self-identifying User-Agent — which is what we send. Unauthenticated, documented rate budget, OpenAPI spec. Verified 2026-09-01. |
| Y Combinator (`ycombinator.com`, `workatastartup.com`) | **Do not scrape** | `robots.txt` allows the job pages, but the terms of use forbid "any data mining, robots, scraping or similar data gathering", and forbid evading a block. Their Algolia search API is the same data and falls under the same terms. Verified 2027-01-01. |
| Hacker News official API (`hacker-news.firebaseio.com`) | **Use freely** | Published for public use; `robots.txt` allows `*.json`. Only YC companies can post HN job stories, so `harvest --from-hn` reads them to find new YC startups, then reads each startup's own ATS board. Verified 2027-01-01. |
| Workable job search (`jobs.workable.com`) | **Use, slowly** | `robots.txt` disallows `/search?…` (the page) but not `/api/v1/jobs`, the JSON the page loads; the job-seeker terms do not restrict automated reading. It throttles per IP: ~50 requests at 1/s on 2027-01-01 brought a 429 lasting minutes, which also blocked the user's own browser. Hence a 10 s gap (`http.HOST_MIN_INTERVAL`) and keyword searches of a page or two. Verified 2027-01-01. |
| Aggregators reselling scraped listings | **Check individually** | Many prohibit redistribution. FreeHire above is the vetted exception; it links out to each employer's own ATS posting. |

Implementation requirements:

- `robots.txt` is checked before every fetch and cached per origin. `respect_robots` may be
  configurable but defaults to `True`, and nothing in the codebase should set it to `False`.
- **A 401 or 403 on `robots.txt` disallows the entire origin.** Only a 404 (or a network error)
  means unrestricted. A missing file says the site published no rules; an access-controlled one
  says the rules exist and are not for us, and reading that as permission would grant this client
  access to precisely the hosts that declined to state terms. This matches stdlib
  `RobotFileParser.read()` and Google's specification. Corrected 2026-08-17: the client previously
  treated every non-200 alike.
- **A 429, a 5xx, or no answer at all (timeout, connection error) on `robots.txt` disallows the origin too**, for that run (RFC 9309: a file the
  server cannot serve means complete disallow). Corrected 2026-12-09, after a throttled Workday
  robots.txt, read as "no rules", let dry runs read boards that Citi and PwC disallow.
- **Rules are matched per RFC 9309** (`http.RobotsRules`): `*` and a trailing `$` are
  wildcards, the longest matching rule wins with Allow winning a tie, and a blank line does not
  end a group. Corrected 2026-12-21: stdlib `RobotFileParser` read `*` literally (ignoring
  `Disallow: /*?sort=`-style rules), took the first match, and dropped every rule after a blank
  line, which is how Zoho Recruit's closing `Disallow: /` went unread.
- **FreeHire (`freehire.me`) — public API, explicitly invited.** Checked 2026-09-01.
  `robots.txt` allows everything but `/my/` and the comment endpoints, and then says in a
  comment: *"Bots and agents: you do not have to scrape these pages. The whole catalogue is a
  public, unauthenticated JSON API... Please send a User-Agent naming your project."* That is
  what `PoliteClient` already sends. `llms.txt` documents a 600 req/min budget with
  `X-RateLimit-*` headers and publishes an OpenAPI spec. No key, no account, no ToS conflict —
  the cleanest source in this project. Use the API, never the HTML.
- **One narrow exception, `http.ROBOTS_EXEMPT_HOSTS`.** `api.ashbyhq.com` answers `/robots.txt`
  with `401 Unauthorized` because its gateway 401s every path it does not route — that is a
  default, not a directive, and `/posting-api/job-board/` is the documented public syndication
  endpoint cleared in the table above. Applying the rule blindly silently stopped this project
  reading *any* Ashby board, which is ten tracked companies including the one holding the two
  best-scoring roles. The exemption is a module constant, not a setting, so adding a host is a code
  change someone reviews; do it only with a justification recorded here and only after actually
  reading that host's API terms. It is an allowlist and must never become a general bypass.
- Identify the bot honestly in `User-Agent`, with a URL a site owner can visit to understand what
  it is and how to block it. Never impersonate a browser to evade detection — that turns a
  technical measure into a circumvented one, which is where the argument gets much worse.
- Per-host rate limit, default 1 req/sec, with backoff on 429 and `Retry-After` honoured. Cache
  aggressively; a second run within the TTL should hit almost no network.
- No paywall, login-wall, or CAPTCHA circumvention. Ever. If a page needs auth, it's out of scope.

---

## Personal data (GDPR / UK GDPR)

An email address that identifies a person is personal data. Role addresses like `careers@acme.com`
generally aren't, which is the main practical reason to prefer them beyond deliverability.

What the code must do:

**Prefer role addresses.** When both a role address and a named individual are available, the
role address wins. This is enforced by the Tier-1 ranking in `docs/contact-discovery.md`.

**Record provenance.** Every `contacts` row stores `source_url` and `discovery_method`. If someone
asks where you got their address, you must be able to answer precisely. A pipeline that can't is
indefensible.

**Data minimisation.** Store what outreach needs — name, email, role title, source — and nothing
more. No scraping social profiles, inferring demographics, or building personal dossiers.

**Support erasure.** `jobhunter purge --email x@y.com` hard-deletes the contact and adds the
address to a suppression list so a later run doesn't rediscover it. The suppression list stores a
hash, not the address, so honouring the request doesn't require retaining the data.

**Lawful basis.** For a personal job search, contacting a named recruiter about a role they're
advertising is a textbook legitimate-interest case: they published a hiring intent, and your
message is directly relevant to it. That basis evaporates if you contact people unrelated to
hiring, or send unsolicited bulk mail. The design constraints below are what keep you inside it.

**Speculative outreach (added 2026-09-15).** `outreach run` will also write to a company that is
hiring but has nothing matching the profile. Of the companies in this database, 627 have a
matching open role and 1,468 are hiring with nothing that matches — so "no opening" nearly always
means "no opening *for you*", which is a different and much better position to write from.

The **open-posting requirement is the load-bearing part, not a nicety.** It is the published
hiring intent, and without it there is no basis at all. So:

- A company with **no open postings is never written to**, even though that excludes only 23 of
  them. The gate is there for the principle, not the count.
- At least one open posting must score on the title component, so the company demonstrably hires
  in the right family, and its postings must mention 2+ profile skills. The message then names
  those actual roles and those actual skills — it cannot be sent unchanged to another company.
- The message says in its subject and its first sentence that it is speculative. Reusing the
  application template would imply a posting that was never there, which is the
  "no implying a prior conversation" rule below.

**Be honest about how sharp this is.** The strict version of the targeting — requiring a *full*
title match — leaves 7 companies, all of them hiring overseas, so it is not a usable alternative.
The shipped bar is partial title overlap, which admits roles like "Business Analytics Associate"
and "GIS Technical Analyst". Those are defensible for a profile that includes Data Analyst, but
they are weaker than a real match and should be understood as such. Speculative mail also only
ever spends budget left over after real applications, so on a good day it sends none.

**A speculative note to a named individual is the weakest case in this project.** A role address
like `careers@` exists to receive unsolicited applications and generally is not personal data at
all; a named recruiter published no posting that this message is answering. Named individuals are
in scope by explicit decision (2026-09-15) rather than by default, role addresses still rank
first, and this is the first thing to turn off — `--no-speculative` — if replies suggest it is
landing badly.

**Retention.** Contacts with no outreach after ~12 months should be purged. Add a
`jobhunter prune --older-than 365d` command in Phase 3.

---

## Outreach (CAN-SPAM / PECR / CASL)

**A send path exists as of 2026-09-15, and it is automatic.** This reverses the earlier
position, which was that no message would ever leave without a human pressing send. That is
recorded here rather than quietly edited out, because the reasoning behind the original rule
still holds and what replaced it has to carry the same weight.

What made the old rule safe was a human in the loop. What makes the new one safe is a budget
small enough that the output is still a job search rather than a campaign, plus cooldowns that
make it structurally impossible to mail the same person repeatedly. Both are enforced in
`outreach/policy.py` and covered test by test:

- **15 messages per day**, counted off `outreach.sent_at` in the database over a trailing
  24 hours, with a hard ceiling of 20 that configuration cannot raise. Counting in the database
  rather than in the process is what makes a scheduler double-fire, a retry, or two terminals
  share one budget instead of each spending it.
- **A 30-day cooldown per address and 14 days per company.** This is not politeness. The
  shortlist holds 594 rows across 379 companies: Zensar appears eleven times under two
  spellings that share one HR inbox, pwc eleven, Google eight. Iterating rows without these
  would have sent twenty-two messages to one person in a single morning.
- **One message per company per run**, so three open roles at one employer produce one email.
- **A specificity floor.** A posting matching fewer than two profile skills is refused outright
  rather than sent a generic note — see the drafter rule below, which is now executable.
- **Suppression checked before every draft and every send**, against both the hashed
  suppression list and the contact's own flag.
- **90–180 seconds between sends**, jittered, so fifteen messages take about forty minutes
  instead of arriving as a burst that looks exactly like what it is.
- **A circuit breaker** that stops the run after three consecutive failures rather than
  hammering a server that is rejecting us.

The volume is the load-bearing part. 15/day of genuinely individual, job-specific mail to
people advertising those jobs is a defensible legitimate-interest case. The same machinery at
200/day would not be, and no amount of per-message quality would fix it.

Every message must be:

- **1:1 and job-specific.** It references *this* posting at *this* company and says something
  concrete about why you fit. If a draft would read identically with the company name swapped,
  the drafter is broken. **This is now executable rather than aspirational**: the drafter names
  the profile skills the scorer matched against *that* description, and refuses to write at all
  when fewer than two match. A posting we can say nothing specific about gets no email, because
  the only alternative is a mail merge.
- **Honestly identified.** Your real name and a real way to reach you.
- **Opt-out-respecting.** One line offering to not follow up. Honour it — that's what the
  `suppressed` flag is for.
- **Non-deceptive.** No fake subject lines, no "re:" on a thread that doesn't exist, no implying
  a prior conversation.

Rate discipline: a handful of messages a day from a personal address. Volume is what converts
a job search into a spam operation, both legally and in the eyes of every spam filter between
you and the recipient. This is why the cap is 15 and the ceiling is 20 — the point is not to
work through the shortlist quickly. A domain that starts sending fifty cold messages a day gets
classified as a spammer within the week, and the replies you actually wanted go to spam along
with everything else.

**One follow-up maximum**, and only after ~7 days. Anything beyond that is harassment and it
doesn't work anyway.

---

## Assisted applying (`jobhunter apply`)

`apply` fills application forms on Greenhouse, Lever and Ashby in a **visible** browser, one job at a
time, and then stops. It is a form-filler working for the person at the keyboard, in the same category
as a password manager's autofill, and it is not a crawler or a bot that applies. So it holds to these
rules:

- **It never submits.** The person reads the filled form, answers what was left, and presses Submit
  themselves. The application is recorded as submitted only on their word.
- **It never touches a CAPTCHA, hCaptcha or demographic survey.** Those stay with the person. Solving
  or bypassing a challenge built to stop automation is prohibited here.
- **It types only what is true and configured.** That means `applicant` fields and the `answers:`
  map in profile.yaml. Anything else (salary, offers, research questions) is left empty and outlined
  in red. It never guesses.
- **It is capped like the sender.** `DAILY_APPLY_CAP` is 10 submissions in 24 hours and
  `COMPANY_COOLDOWN` is one employer per 14 days. Both are code constants, not settings.
- **robots.txt:** Greenhouse and Lever allow these pages. Ashby disallows `/api/`, which its
  application page calls as it renders. Those rules govern crawlers. A page opened because a person
  chose that job and is watching it load is a user agent, not a crawl. That is the line that rules
  Dover out for discovery and still lets a person apply to a Dover job by hand.

## SMTP verification ethics

RCPT probing is a grey area. It's widely done and technically just an unfinished SMTP
conversation, but at volume it looks exactly like the reconnaissance step of a spam operation,
and mail providers treat it that way.

- Off by default (`verify_emails=False`).
- Never issue `DATA`. The probe must be structurally incapable of delivering a message.
- Serial, delayed, hard-capped per domain. Stop on first `valid`.
- Cache for ~30 days. Re-probing the same address is pure downside.
- Accept `unknown` gracefully. Google and Microsoft won't tell you, and pressing them just gets
  your IP rate-limited.

If verification feels uncomfortable, leave it off. Tier-1 role addresses need no verification and
are the addresses you actually want.

---

## What this project will not do

Keep this list in mind if a future task seems to require crossing it. If one does, stop and raise
it rather than implementing it.

- Scrape LinkedIn/Indeed or any login-walled source
- Solve or bypass CAPTCHAs, or rotate IPs/proxies to evade rate limits
- Spoof `User-Agent` to impersonate a human browser
- Send email in bulk. Automatic sending exists as of 2026-09-15 but is capped at 15/day
  with a hard ceiling of 20; see the Outreach section. Raising that ceiling is a decision
  somebody has to make in a diff, not a configuration change
- Harvest contacts unrelated to an actual open role
- Store personal data without a source URL
- Sell, share, or publish the contact database
- Ignore an opt-out or erasure request

---

## Quick self-check before a run

1. Is every source either a public ATS API or a robots-allowed page? 
2. Is the rate limit at or below 1 req/sec per host? 
3. Does every contact row have a `source_url`? 
4. Would each draft embarrass you if the recipient forwarded it to the hiring manager? 
5. Is the daily cap still at or below 20, and are the cooldowns still in force?
   (`jobhunter outreach status` answers both.)
