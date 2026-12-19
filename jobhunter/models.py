"""SQLAlchemy ORM models plus the RawJob transport object."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Current UTC time, timezone-aware. Every timestamp column is a UTCDateTime."""
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """A DateTime that is UTC-aware in Python and naive UTC in SQLite.

    SQLite drops the offset on write, so a plain DateTime came back naive while
    `utcnow()` is aware, and `utcnow() - row.sent_at` raised TypeError -- which
    is how the outreach cooldown crashed on the second run. Normalising here, in
    the one place every column passes through, leaves the stored text exactly as
    before and makes the two sides always comparable. Naive input is taken as UTC.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=timezone.utc) if value is not None else None


def hash_email(email: str) -> str:
    """Stable hash for the suppression list.

    Normalisation lives here rather than at each call site so that a write and a
    later lookup cannot disagree about casing or stray whitespace — a mismatch
    would silently un-suppress an address someone asked to be forgotten.
    """
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


# Suffixes stripped when matching one spelling of a company name against another.
# Shared by the contact importer, the outreach cooldowns and domain inference.
# "Zensar Technologies" in a sheet and "Zensar" in the DB are one
# employer, and failing to join them creates a second contact row that the
# per-contact cooldown then has to catch after the fact.
#
# Split into two lists because the failure modes are not symmetric. Attaching a
# contact to the wrong employer means mailing strangers, so over-merging is far
# worse than under-merging, and the rules are deliberately lopsided.

# Long and unambiguous: safe to strip even when run together with the name, as
# ATS slugs do ("Citigroup", "Aeratechnology"). Nothing short enough to appear
# inside an ordinary word belongs here.
_GLUED_SUFFIXES = (
    "technologies",
    "technology",
    "solutions",
    "consulting",
    "international",
    "corporation",
    "enterprises",
    "industries",
    "holdings",
    "services",
    "systems",
    "limited",
    "private",
    "group",
)

# Short and ambiguous: only ever stripped as a separate word. Stripping these by
# characters turns "Cisco" into "cis" and "Telecom" into "tele", which is how a
# join key starts merging unrelated employers.
_WORD_SUFFIXES = frozenset(
    {
        "co",
        "com",
        "inc",
        "llc",
        "ltd",
        "plc",
        "pvt",
        "corp",
        "company",
        "global",
        "india",
        "labs",
        "gmbh",
        "sa",
        "ag",
        "bv",
        "nv",
        "oy",
        "ab",
    }
)

_MIN_KEY = 3


def company_key(name: str) -> str:
    """Normalised join key for a company name. Conservative by design.

    Over-merging attaches an HR contact to an employer they do not work for and
    then mails them about it, so every rule here errs toward leaving two names
    apart rather than guessing they are one.
    """
    tokens = [t for t in re.split(r"[^a-z0-9]+", (name or "").lower()) if t]
    if not tokens:
        return ""
    # Drop trailing corporate words, but never the whole name: a company really
    # called "Group" or "Co" has to survive as itself.
    # A trailing bare number ("Brillio 2", "weekday-1") is a board's way of telling
    # two accounts apart, not part of the employer's name.
    while len(tokens) > 1 and (tokens[-1] in _WORD_SUFFIXES or tokens[-1].isdigit()):
        tokens.pop()

    s = "".join(tokens)
    changed = True
    while changed and len(s) > _MIN_KEY:
        changed = False
        for suffix in _GLUED_SUFFIXES:
            if s.endswith(suffix) and len(s) - len(suffix) >= _MIN_KEY:
                s, changed = s[: -len(suffix)], True
    return s


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    domain: Mapped[str | None] = mapped_column(String(255), index=True)
    ats: Mapped[str | None] = mapped_column(String(50))
    ats_token: Mapped[str | None] = mapped_column(String(255))
    careers_url: Mapped[str | None] = mapped_column(String(500))
    # Domain-level property, cached so we do not re-probe every run.
    catch_all: Mapped[bool | None] = mapped_column(Boolean)
    email_pattern: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    jobs: Mapped[list[Job]] = relationship(back_populates="company")
    contacts: Mapped[list[Contact]] = relationship(back_populates="company")


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("content_hash", name="uq_jobs_content_hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Indexed: closing a board's removed postings looks them up by company,
    # once per target per scan, and without it each lookup read the whole table.
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    source: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(500))
    canonical_title: Mapped[str] = mapped_column(String(500), index=True)
    seniority: Mapped[str | None] = mapped_column(String(50))
    min_years: Mapped[int | None] = mapped_column(Integer)
    location: Mapped[str | None] = mapped_column(String(255))
    remote: Mapped[bool] = mapped_column(Boolean, default=False)
    description: Mapped[str | None] = mapped_column(Text)
    # Indexed: upsert_job looks a posting up by URL when its hash misses.
    url: Mapped[str] = mapped_column(String(1000), index=True)
    posted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)

    # Lifecycle: a posting disappearing is itself signal, so closing keeps the
    # row. Only `jobhunter prune` deletes, and only rows closed long ago.
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    fit_score: Mapped[int | None] = mapped_column(Integer, index=True)
    fit_reasons: Mapped[dict | None] = mapped_column(JSON)

    company: Mapped[Company] = relationship(back_populates="jobs")


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("company_id", "email", name="uq_contact_company_email"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    email: Mapped[str] = mapped_column(String(320), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="role")  # role | person
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    role_title: Mapped[str | None] = mapped_column(String(255))

    # Provenance is a GDPR requirement, not a nice-to-have: you must be able to
    # say where any personal data came from.
    source_url: Mapped[str | None] = mapped_column(String(1000))
    discovery_method: Mapped[str] = mapped_column(String(50))  # scraped | pattern | inferred
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    verify_status: Mapped[str] = mapped_column(String(20), default="unknown")
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    suppressed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    company: Mapped[Company] = relationship(back_populates="contacts")


class Application(Base):
    """A job handled through `jobhunter apply`: submitted by the user, or skipped.

    Recorded only on the user's word, after they have pressed Submit themselves;
    the tool never submits. Any row, either status, keeps the job out of the
    queue for good.
    """

    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), unique=True)
    status: Mapped[str] = mapped_column(String(20))  # submitted | skipped
    decided_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class FormQuestion(Base):
    """A question met on an application form, and the answer last typed for it.

    Filled by `jobhunter apply` as you answer forms, so a question asked by many
    employers ("Current CTC", "Expected CTC") is typed once. Only single-line
    answers are ever reused: a cover letter or a "why us" belongs to one company.
    """

    __tablename__ = "form_questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(500), unique=True)  # apply.clean_label form
    answer: Mapped[str | None] = mapped_column(Text)
    multiline: Mapped[bool] = mapped_column(Boolean, default=False)
    times_seen: Mapped[int] = mapped_column(Integer, default=0)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_url: Mapped[str | None] = mapped_column(String(1000))


class Outreach(Base):
    """One application email: drafted, then sent by `jobhunter outreach send`.

    A send path exists as of 2026-09-15 and is automatic. What keeps that
    defensible is not a human clicking each time but the gates in
    `outreach/policy.py` — a daily cap counted off `sent_at`, per-contact and
    per-company cooldowns, and the suppression list. See docs/compliance.md.

    `sent_at` is deliberately separate from `created_at`: the daily cap counts
    messages that actually left, so a draft written at 23:59 and sent at 00:01
    belongs to the second day's budget, and a run that drafts fifty but sends
    fifteen is counted honestly.
    """

    __tablename__ = "outreach"
    # One job is mailed to one person exactly once, enforced by the database
    # rather than by remembering to check. See _ADDED_INDEXES in db.py for the
    # same constraint applied to databases that predate it.
    __table_args__ = (UniqueConstraint("job_id", "contact_id", name="uq_outreach_job_contact"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"))
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"))
    subject: Mapped[str] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    # draft -> sent, or draft -> failed. 'replied' is set by the reply tracker,
    # which does not exist yet and needs a Gmail read scope.
    status: Mapped[str] = mapped_column(String(20), default="draft")

    # 'application' -> we applied to job_id. 'speculative' -> no role matched, and
    # job_id is the posting the message cites as evidence the company is hiring.
    #
    # Speculative rows point at a real job rather than carrying a NULL because
    # job_id is NOT NULL and SQLite cannot drop that without rebuilding the
    # table -- which db.py says is the signal to adopt Alembic, not to hand-roll.
    # It is also the more honest record: the message does name that posting.
    kind: Mapped[str] = mapped_column(String(20), default="application")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    gmail_message_id: Mapped[str | None] = mapped_column(String(255), default=None)


class Suppression(Base):
    """Addresses that must never be (re)discovered, stored as a hash.

    Storing the hash rather than the address is what makes an erasure request
    genuinely honourable: suppressing a contact must not require retaining the
    personal data the request asked you to delete.
    """

    __tablename__ = "suppressions"

    id: Mapped[int] = mapped_column(primary_key=True)
    email_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # "scan", "scan-partial" or "contacts". Anything that reasons about scan
    # history -- `--since last-scan`, closing jobs no scan has seen -- must filter
    # on it, or a contacts run would read as a scan that found nothing. Only a
    # "scan" covered every target, so only it counts toward closing.
    kind: Mapped[str] = mapped_column(String(20), default="scan")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    jobs_seen: Mapped[int] = mapped_column(Integer, default=0)
    jobs_new: Mapped[int] = mapped_column(Integer, default=0)
    contacts_found: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list | None] = mapped_column(JSON)


# --------------------------------------------------------------------------- #
# Transport object: what source adapters return before normalization.
# --------------------------------------------------------------------------- #

_WS = re.compile(r"\s+")
_ZERO_WIDTH = re.compile(r"[​‌‍﻿]")
_GENDER_TAG = re.compile(r"\b(m/f/d|m/w/d|f/m/d|w/m/d|d/f/m|d/m/w|h/f|m/w|m/f)\b")
_BRACKETED = re.compile(r"[(\[]([^)\]]*)[)\]]")
# Segment separators inside a title. Deliberately excludes "/": it appears
# mid-word ("AM/ Manager") far more often than it separates a location.
_SEGMENTS = re.compile(r"\s+[-–—|]\s+|\s*[,;]\s+")
_LOCATION_WORDS = ("remote", "hybrid", "onsite", "on-site", "work from home", "wfh", "anywhere")

# Cities and regions that show up as a trailing title segment. Not exhaustive and
# never will be — the point is to catch the common cases so that a *role*
# qualifier ("- Platform Team") is not mistaken for a location and discarded.
# Weighted toward India because that is where the configured targets hire.
_GEO = frozenset(
    """bengaluru bangalore blr mumbai bombay pune delhi ncr gurgaon gurugram noida hyderabad
    chennai kolkata ahmedabad jaipur kochi cochin coimbatore indore chandigarh trivandrum
    thiruvananthapuram mysore mysuru nagpur bhubaneswar vizag visakhapatnam india
    berlin london manchester edinburgh dublin amsterdam rotterdam paris munich hamburg
    frankfurt cologne zurich geneva barcelona madrid lisbon porto warsaw krakow stockholm
    copenhagen oslo helsinki milan rome vienna prague budapest bucharest athens istanbul
    york nyc sf seattle austin boston chicago denver atlanta dallas houston philadelphia
    phoenix portland miami toronto vancouver montreal ottawa
    singapore tokyo osaka seoul beijing shanghai shenzhen taipei sydney melbourne brisbane
    perth auckland wellington dubai doha riyadh cairo lagos nairobi johannesburg
    usa us america canada uk england scotland ireland germany france spain italy portugal
    netherlands belgium poland sweden norway denmark finland switzerland austria greece
    australia japan china korea brazil mexico argentina israel uae singapore
    emea apac amer latam noram europe asia global worldwide onsite""".split()
) | {
    "new york",
    "san francisco",
    "bay area",
    "los angeles",
    "san diego",
    "new delhi",
    "hong kong",
    "tel aviv",
    "abu dhabi",
    "sao paulo",
    "mexico city",
    "cape town",
    "united states",
    "united kingdom",
    "south korea",
    "new zealand",
    "south africa",
    "north america",
    "south america",
    "latin america",
    "middle east",
    "greater noida",
}

# Measured 2026-11-27 on the 5,014 jobs scoring 50+: the median description is
# 905 characters and 86% state no years requirement at all, so neither "short"
# (under 1,500: 84% of rows) nor "no years stated" makes a useful flag. Under
# 300 characters there is nothing to check: 436 rows, 9%. Oracle's one-line
# ShortDescriptionStr, stored when its detail is past the cap, is one of these.
STUB_DESCRIPTION_CHARS = 300

_SENIORITY = [
    ("intern", ("intern", "internship", "trainee")),
    ("junior", ("junior", "jr.", "entry level", "entry-level", "graduate", "new grad")),
    ("staff", ("staff", "principal", "distinguished", "fellow")),
    ("lead", ("lead", "manager", "head of", "director", "vp ", "chief")),
    ("senior", ("senior", "sr.", "sr ")),
    ("mid", ("engineer ii", "engineer 2", "mid-level")),
]
_REMOTE = ("remote", "work from home", "wfh", "distributed", "anywhere")


def seniority_in(text: str | None) -> str | None:
    """The level a text's needles name. Substrings, so "Fellowship" reads as staff."""
    hay = (text or "").lower()
    for level, needles in _SENIORITY:
        if any(n in hay for n in needles):
            return level
    return None


class RawJob(BaseModel):
    """Source adapters emit these; the normalizer turns them into Job rows."""

    source: str
    external_id: str | None = None
    title: str
    location: str | None = None
    description: str | None = None
    url: str
    posted_at: datetime | None = None
    company_name: str | None = None

    # Several ATSs expose remote and seniority as real fields rather than
    # something to infer from the title (Ashby's `isRemote`, Lever's
    # `workplaceType`, SmartRecruiters' `experienceLevel`). docs/sources.md calls
    # those authoritative, so adapters need a channel to pass them through.
    # None means "this source gave no signal" — fall back to text inference.
    remote: bool | None = None
    seniority_hint: str | None = None
    # Years the source says the role needs, read from a description it holds
    # and we may not: FreeHire passes on only the first 1,000 characters.
    min_years: int | None = None

    def _is_location_like(self, segment: str) -> bool:
        """Is this title segment a place rather than part of the role?

        The distinction matters more than it looks. Dropping every trailing
        segment collapses "Engineering Manager - Platform Team" and
        "Engineering Manager - Pune" into one hash, so one of two real openings
        silently disappears. Measured against live boards, being indiscriminate
        here lost 12% of postings. When in doubt this returns False: a duplicate
        row is visible and harmless, a dropped job is invisible and costly.
        """
        seg = segment.strip().strip(".-–—|:").strip()
        if not seg or len(seg) > 40:
            return False
        if any(w in seg for w in _LOCATION_WORDS):
            return True
        if seg in _GEO:
            return True
        tokens = [t for t in re.split(r"[\s,/]+", seg) if t]
        if tokens and all(t in _GEO for t in tokens):
            return True
        # The job's own location field is the most reliable signal available:
        # "- Bangalore" on a job located in "Bangalore, Karnataka" is redundant.
        location = _ZERO_WIDTH.sub("", (self.location or "").lower())
        return bool(location) and len(seg) > 2 and seg in location

    def canonical_title(self) -> str:
        """Strip the noise companies add so the same role dedupes across sources.

        Removes gendered job-ad tags, location qualifiers and bracketed places,
        while *keeping* anything that distinguishes one role from another.
        """
        t = _ZERO_WIDTH.sub("", self.title.lower())
        t = _GENDER_TAG.sub(" ", t)
        # "(Remote)" and "[US]" go; "(Models)" and "(4+ YOE)" stay, because they
        # are what tells two otherwise identically-titled openings apart.
        t = _BRACKETED.sub(
            lambda m: " " if self._is_location_like(m.group(1)) else f" {m.group(1)} ", t
        )
        segments = _SEGMENTS.split(t)
        kept = [segments[0]] + [s for s in segments[1:] if not self._is_location_like(s)]
        t = " ".join(kept)
        t = re.sub(r"[^a-z0-9+#\s]", " ", t)
        return _WS.sub(" ", t).strip()

    def detect_seniority(self) -> str | None:
        """A source-provided level beats parsing the title; fall back to needles."""
        return seniority_in(self.seniority_hint) or seniority_in(self.title)

    def detect_remote(self) -> bool:
        if self.remote is not None:
            return self.remote
        hay = f"{self.title} {self.location or ''}".lower()
        return any(n in hay for n in _REMOTE)

    def _title_location_hints(self) -> list[str]:
        """Places named in the title that the location field does not already cover.

        Greenhouse hands back both "Engineering Manager - Bangalore" and
        "Engineering Manager - Pune" with ``location.name == "Bangalore"``. Once
        canonical_title has stripped the city, nothing distinguishes them and one
        of two real openings vanishes. Keeping the surplus city out of
        canonical_title (so the role reads cleanly) but inside the hash resolves
        that without reintroducing the noise.
        """
        location = _ZERO_WIDTH.sub("", (self.location or "").lower())
        t = _GENDER_TAG.sub(" ", _ZERO_WIDTH.sub("", self.title.lower()))
        candidates = [m.group(1) for m in _BRACKETED.finditer(t)]
        candidates += _SEGMENTS.split(_BRACKETED.sub(" ", t))[1:]

        hints: set[str] = set()
        for segment in candidates:
            seg = segment.strip().strip(".-–—|:").strip()
            if not seg or not self._is_location_like(seg):
                continue
            if any(w in seg for w in _LOCATION_WORDS):
                continue  # remote/hybrid is carried by detect_remote(), not the hash
            if seg in location:
                continue  # redundant with the location field
            hints.add(seg)
        return sorted(hints)

    def compute_hash(self, company_name: str) -> str:
        """Dedup key. Deliberately excludes source and external_id so the same role
        posted on an ATS board and the company's own page collapses into one row."""
        parts = [
            company_name.strip().lower(),
            self.canonical_title(),
            _WS.sub(" ", (self.location or "").lower()).strip(),
            ",".join(self._title_location_hints()),
        ]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()
