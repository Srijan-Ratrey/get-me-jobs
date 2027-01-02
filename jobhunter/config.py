"""Configuration: settings from env, targets and profile from YAML."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlparse

import yaml
from pydantic import AliasChoices, BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime knobs. Override any of these via .env or environment variables."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="JOBHUNTER_", extra="ignore")

    db_url: str = "sqlite+pysqlite:///jobhunter.db"
    cache_dir: Path = Path(".cache")

    # Politeness. Lower these at your own risk; they are what keep you unblocked.
    requests_per_second: float = 1.0
    max_concurrency: int = 5
    request_timeout: float = 20.0
    max_retries: int = 3
    respect_robots: bool = True
    cache_ttl_seconds: int = 6 * 3600
    # Base of the exponential backoff between retries. Configurable so tests can
    # exercise the retry path without actually sleeping 2 + 4 + 8 seconds.
    retry_backoff_base: float = 2.0

    # Identify yourself. A real contact URL here dramatically reduces the odds of a block.
    user_agent: str = "JobHunterBot/0.1 (personal job search; +https://example.com/about-this-bot)"

    # SMTP verification. Off by default: it is optional enrichment, and careless
    # probing gets your IP blocklisted.
    verify_emails: bool = False
    smtp_helo_host: str = "example.com"
    smtp_mail_from: str = "verify@example.com"
    smtp_timeout: float = 10.0
    smtp_delay_seconds: float = 3.0

    # Contact discovery
    enable_pattern_guessing: bool = True
    max_guesses_per_domain: int = 6

    # ---- Outreach ------------------------------------------------------- #
    # A send path exists as of 2026-09-15 and runs unattended. These numbers are
    # the whole reason that is defensible rather than a spam operation, so they
    # are settings with deliberately conservative defaults and a hard ceiling
    # the settings cannot raise. See docs/compliance.md.
    daily_send_cap: int = 15
    # Counted off outreach.sent_at in the database, never off a counter held in
    # the process, so a cron double-fire or a retried run cannot exceed it.
    hard_daily_send_ceiling: int = 20

    # The shortlist holds 594 rows across 379 companies: Zensar appears 11 times
    # under two spellings, pwc 11, Google 8. Iterating rows without these would
    # mail one HR inbox twenty-two times in a morning. They are correctness, not
    # etiquette.
    contact_cooldown_days: int = 30
    company_cooldown_days: int = 14

    # Seconds between sends, jittered. Fifteen messages spread over ~40 minutes
    # rather than a burst that looks exactly like a script.
    send_spacing_min_seconds: float = 90.0
    send_spacing_max_seconds: float = 180.0

    # Stop rather than hammer a server that is rejecting us.
    send_failure_circuit_breaker: int = 3

    # Gmail OAuth. Both are gitignored; token.json alone is enough to send mail
    # as you. Scope is send-only — this token cannot read the mailbox. The app
    # password below is the other option, and does not have that property.
    gmail_credentials_path: Path = Path("credentials.json")
    gmail_token_path: Path = Path("token.json")

    # `export --to-sheets` reuses the OAuth client above, but keeps its own
    # token: its scope is drive.file, which sees only what this tool uploaded.
    sheets_token_path: Path = Path("sheets-token.json")

    # Gmail over SMTP, as an alternative to the OAuth client above: setting an
    # app password is what selects it, so there is no third knob to disagree
    # with. Not equivalent, and the difference is not in your favour — an app
    # password also opens IMAP, so it can read the mailbox where the
    # `gmail.send` scope cannot. Keep .env gitignored. See outreach/sender.py.
    gmail_app_password: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "JOBHUNTER_GMAIL_APP_PASSWORD", "JOBHUNTER_APP_PASSWORD", "APP_PASSWORD"
        ),
    )
    gmail_smtp_host: str = "smtp.gmail.com"
    gmail_smtp_port: int = 465


class Target(BaseModel):
    """One company to watch."""

    name: str
    domain: str | None = None
    ats: str | None = None  # an adapter name; see sources/registry.py
    ats_token: str | None = None
    careers_url: str | None = None
    contact_pages: list[str] = Field(default_factory=list)

    # Saved-search filters, for sources that read a catalogue rather than one
    # company's board (currently only `ats: freehire`). Left empty by every
    # ordinary company entry.
    search: dict = Field(default_factory=dict)

    # Kept in the file but skipped by `scan`: a board that costs scan time and
    # yields little. Its open jobs close through the unseen-jobs sweep, since
    # nothing vouches for them any more; unpausing reopens whatever is still up.
    paused: bool = False


class Applicant(BaseModel):
    """Who is applying. Drives the outreach drafter's signature and attachment.

    Separate from the rest of Profile because this is identity rather than
    search criteria, and because every field here ends up in a message sent to
    a real person: `compliance.md` requires honest identification and a working
    reply path, so none of it may be blank or invented.
    """

    name: str = ""
    email: str = ""
    phone: str = ""
    links: list[str] = Field(default_factory=list)
    # An application email with no CV attached is close to useless, so the
    # sender refuses to run when this is unset or unreadable rather than
    # quietly mailing without it.
    resume_path: str = ""

    # Evidence, and the whole reason a draft is worth reading. Without it the
    # drafter can only assert — "that is the work I have been doing" — which is
    # what every other application says and what a recruiter screening on
    # outcomes skims straight past. One paragraph per entry, naming what was
    # built and what it moved, with the numbers left in.
    achievements: list[str] = Field(default_factory=list)

    # Dropped in verbatim; nothing here is inferred. Each is optional, and the
    # sentence they form is assembled from whichever are present.
    education: str = ""
    location: str = ""
    availability: str = ""

    # Subject-line evidence, seen before the mail is opened. Keep it short —
    # it follows the role title. Empty falls back to "Application: <role>".
    headline: str = ""

    # Answers `jobhunter apply` may type into application forms: a regex matched
    # against the field's label, and the text to enter. Only what you would
    # answer the same way everywhere ("notice period": "Immediately"); anything
    # not listed is left empty and highlighted for you to answer by hand.
    answers: dict[str, str] = Field(default_factory=dict)

    def is_complete(self) -> list[str]:
        """Missing fields that would make a message dishonest or unusable."""
        missing = [f for f in ("name", "email", "resume_path") if not getattr(self, f).strip()]
        return missing


class Profile(BaseModel):
    """What you are looking for. Drives fit scoring."""

    applicant: Applicant = Field(default_factory=Applicant)
    titles: list[str] = Field(default_factory=list)
    must_have_keywords: list[str] = Field(default_factory=list)
    nice_to_have_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    remote_only: bool = False
    seniority: list[str] = Field(default_factory=list)
    min_score: int = 40

    # A posting demanding more experience than this is a senior role regardless
    # of what its title says, and is scored as a hard zero. None disables the
    # check. See matching/scorer.py for why the *smallest* stated requirement in
    # a description is the one that counts.
    max_years_experience: int | None = None

    # Languages you can work in. A posting that requires one you do not list
    # ("fluent German required", "native Kannada") is a hard zero. Empty leaves
    # the check off, since nobody should lose postings to a field they never set.
    languages: list[str] = Field(default_factory=list)

    # Security clearances (US TS/SCI, UK SC/DV, and the like) are tied to
    # citizenship. Unless you could hold one, a posting that requires one is a
    # hard zero.
    eligible_for_clearance: bool = False


def load_targets(path: str | Path) -> list[Target]:
    data = yaml.safe_load(Path(path).read_text()) or {}
    # `companies:` with nothing under it parses to None rather than [], and a
    # bare key is an easy state to leave the file in by hand.
    return [Target(**t) for t in (data.get("companies") or [])]


def load_profile(path: str | Path) -> Profile:
    data = yaml.safe_load(Path(path).read_text()) or {}
    return Profile(**(data.get("profile") or data))


# --------------------------------------------------------------------------- #
# Importing a company list from a spreadsheet
# --------------------------------------------------------------------------- #

# Header aliases, matched after normalising to lowercase alphanumerics. Real
# spreadsheets say "Career page", "Careers URL", "careers_url" and mean the same.
_NAME_HEADERS = ("company", "companyname", "name", "employer", "organisation", "organization")
_URL_HEADERS = (
    "careerpage",
    "careerspage",
    "careerurl",
    "careersurl",
    "careers",
    "career",
    "jobspage",
    "jobsurl",
    "url",
    "link",
    "website",
)
_DOMAIN_HEADERS = ("domain", "companydomain", "site", "homepage")


def _normalise_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _pick_column(headers: dict[str, str], candidates: Sequence[str]) -> str | None:
    """First header whose normalised form matches a candidate, in candidate order."""
    return next((headers[c] for c in candidates if c in headers), None)


# Hosts that belong to an ATS vendor rather than to an employer. Deliberately
# duplicated at this layer rather than imported from sources.careers_page, which
# depends on this module. Kept short: it only needs the hosts a careers-page URL
# might plausibly point at.
ATS_HOSTS = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
    "smartrecruiters.com",
    "recruitee.com",
    "personio.de",
    "personio.com",
    "teamtailor.com",
    "bamboohr.com",
    "myworkdayjobs.com",
    "dover.com",
    "workday.com",
    "keka.com",
    "darwinbox.in",
    "darwinbox.com",
    "zohorecruit.com",
    "zohorecruit.in",
    "oraclecloud.com",
    "freshteam.com",
    "icims.com",
    "successfactors.com",
    "jobvite.com",
    "recruiterbox.com",
    "turbohire.co",
    "instahyre.com",
    "hirist.com",
    # Aggregators and marketplaces: also not the employer, and scraping them for
    # a company's hiring address finds the aggregator's own contact details.
    "wellfound.com",
    "angel.co",
    "ycombinator.com",
    "trakstar.com",
)


def host_of(url_or_host: str | None) -> str | None:
    """Lower-case host of a URL or a bare host: no scheme, credentials, port,
    path, query, trailing dot or leading "www.". The one place this is done, so
    a port or query string can never end up stored as a company domain."""
    text = (url_or_host or "").strip()
    host = urlparse(text if "://" in text else f"//{text}").hostname if text else None
    return host.rstrip(".").removeprefix("www.") or None if host else None


def domain_from_url(url: str | None) -> str | None:
    """Company domain from a careers-page URL, or None if it is an ATS host.

    A surprising number of companies list an ATS URL as their careers page, so
    checking the input is not enough — the result has to be checked too. Getting
    this wrong points contact discovery at the ATS vendor: it would scrape
    ``apply.workable.com/careers`` looking for the employer's hiring address,
    and no domain at all is better than the wrong one.
    """
    host = host_of(url)
    if not host:
        return None
    if any(host == ats or host.endswith(f".{ats}") for ats in ATS_HOSTS):
        return None
    return host


def load_company_csv(path: str | Path) -> tuple[list[Target], list[str]]:
    """Read a company list from CSV. Returns (targets, skipped_reasons).

    Skips are returned rather than logged away: a spreadsheet row that silently
    vanishes is a company you think you are watching and are not.
    """
    text = Path(path).read_text(encoding="utf-8-sig")  # tolerate a BOM
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError(f"{path} has no header row")

    headers = {_normalise_header(h): h for h in reader.fieldnames if h}
    name_col = _pick_column(headers, _NAME_HEADERS)
    url_col = _pick_column(headers, _URL_HEADERS)
    domain_col = _pick_column(headers, _DOMAIN_HEADERS)
    if not name_col:
        raise ValueError(f"{path}: no company-name column found in {reader.fieldnames}")
    if not url_col:
        raise ValueError(f"{path}: no careers-URL column found in {reader.fieldnames}")

    targets: list[Target] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for line, row in enumerate(reader, start=2):
        name = (row.get(name_col) or "").strip()
        url = (row.get(url_col) or "").strip()
        if not name and not url:
            continue  # a blank spacer row is not worth reporting
        if not name:
            skipped.append(f"line {line}: no company name")
            continue
        if not url.lower().startswith(("http://", "https://")):
            skipped.append(f"{name}: careers URL is not http(s) ({url!r})")
            continue
        key = name.lower()
        if key in seen:
            skipped.append(f"{name}: duplicate row in the CSV")
            continue
        seen.add(key)
        targets.append(
            Target(
                name=name,
                careers_url=url,
                domain=(row.get(domain_col) or "").strip().lower() or domain_from_url(url)
                if domain_col
                else domain_from_url(url),
            )
        )
    return targets, skipped


_BLOCK_KEY = re.compile(r"^companies:[ \t]*$", re.MULTILINE)
_ANY_KEY = re.compile(r"^companies:[ \t]*(.*)$", re.MULTILINE)


def append_targets(path: str | Path, targets: list[Target], *, note: str = "") -> int:
    """Append targets to a companies YAML, skipping names already present.

    Appends as text rather than re-dumping the parsed YAML, because a safe_dump
    round-trip discards every comment in the file — and those comments carry the
    provenance of the hand-verified entries. Appending sequence items after a
    trailing comment block is fine: comments do not end a YAML sequence.

    Two things this has to be careful about. A ``companies: []`` flow-style value
    cannot take appended block items at all, so the key is rewritten to block form
    first. And because this edits a file the user curates by hand, the result is
    re-parsed before being kept — a corrupted companies.yaml would be a genuinely
    costly thing to do silently.
    """
    target_path = Path(path)
    original = target_path.read_text(encoding="utf-8") if target_path.exists() else ""
    # Counted as entries, not names: a hand-edited file can hold the same name
    # twice, and comparing unique names against entries after the append would
    # reject every write to it.
    before = load_targets(target_path) if original else []
    existing = {t.name.strip().lower() for t in before}
    fresh: list[Target] = []
    for target in targets:
        # Within the batch too: harvest probes an Ashby board under every casing
        # it has a token for ("FlutterFlow", "flutterflow"), and all of them
        # answer as the same board under the same name.
        key = target.name.strip().lower()
        if key not in existing:
            existing.add(key)
            fresh.append(target)
    if not fresh:
        return 0

    body = original
    if not _BLOCK_KEY.search(body):
        match = _ANY_KEY.search(body)
        if match and match.group(1).strip() in ("", "[]", "~", "null"):
            # `companies: []` -> `companies:` so block items can follow.
            body = body[: match.start()] + "companies:" + body[match.end() :]
        elif match:
            raise ValueError(
                f"{path}: `companies` is an inline list; rewrite it in block form "
                "(one `- name:` per line) before appending"
            )
        else:
            body = (body.rstrip("\n") + "\n\ncompanies:\n") if body.strip() else "companies:\n"

    lines = ["", f"  # {note}" if note else "  # appended by `jobhunter resolve`"]
    for target in fresh:
        lines.append(f"  - name: {_yaml_scalar(target.name)}")
        for field in ("domain", "ats", "ats_token", "careers_url"):
            if value := getattr(target, field, None):
                lines.append(f"    {field}: {_yaml_scalar(value)}")

    updated = body.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    target_path.write_text(updated, encoding="utf-8")
    try:
        written = load_targets(target_path)
    except Exception as exc:  # restore the file before re-raising
        target_path.write_text(original, encoding="utf-8")
        raise ValueError(f"{path}: append produced invalid YAML, file restored ({exc})") from exc
    if len(written) != len(before) + len(fresh):
        target_path.write_text(original, encoding="utf-8")
        raise ValueError(
            f"{path}: expected {len(before) + len(fresh)} companies after append, "
            f"found {len(written)}; file restored"
        )
    return len(fresh)


def _yaml_scalar(value: str) -> str:
    """Quote a scalar only when YAML would not read it back as the same string.

    Testing the round trip rather than listing special characters also catches
    values YAML retypes -- a board token `123`, `yes` or `2024-01-01` would come
    back as an int, a bool or a date. JSON's quoting is valid YAML.
    """
    text = str(value)
    try:
        if yaml.safe_load(text) == text:
            return text
    except yaml.YAMLError:
        pass
    return json.dumps(text, ensure_ascii=False)


settings = Settings()
