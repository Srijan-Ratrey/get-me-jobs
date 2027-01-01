"""The jobhunter CLI. Presentation only — orchestration lives in pipeline.py.

This is the one module allowed to print.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.table import Table
from sqlalchemy import func, select

from . import db, pipeline
from . import export as export_module
from . import harvest as harvest_module
from .config import load_company_csv, load_profile, load_targets, settings
from .matching.scorer import matches_location
from .models import Application, Company, Job, Run

app = typer.Typer(
    add_completion=False,
    help="Discover job openings, resolve a hiring contact, score fit against your profile.",
)
console = Console()

COMPANIES_YAML = Path("companies.yaml")
PROFILE_YAML = Path("profile.yaml")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(message)s",
        handlers=[RichHandler(console=console, rich_tracebacks=True, show_path=False)],
    )


@app.callback()
def main(verbose: bool = typer.Option(False, "--verbose", "-v", help="Show debug logging.")):
    _setup_logging(verbose)


def _require(path: Path, what: str) -> None:
    if not path.exists():
        console.print(f"[red]{path} not found.[/] Run [bold]jobhunter init[/] first ({what}).")
        raise typer.Exit(1)


# --------------------------------------------------------------------------- #


def _open_run(kind: str, dry_run: bool) -> int | None:
    """Record a run before it starts, so --since last-scan never hides its jobs."""
    if dry_run:
        return None
    with db.session_scope() as session:
        return db.start_run(session, kind=kind).id


def _close_run(run_id: int | None, **counts) -> None:
    if run_id is not None:
        with db.session_scope() as session:
            db.finish_run(session, session.get(Run, run_id), **counts)


def _progress() -> Progress:
    """The one progress bar every long-running command shows."""
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        console=console,
    )


@app.command()
def init(
    force: bool = typer.Option(False, "--force", help="Overwrite existing YAML files."),
) -> None:
    """Create the database and starter companies.yaml / profile.yaml."""
    db.init_db()
    console.print(f"[green]✓[/] database ready at [bold]{settings.db_url}[/]")

    # Bootstrap from the shipped *.example.yaml. Copying `companies.yaml` onto
    # itself is what this used to do when run from the repo root, which silently
    # did nothing and left a fresh clone with no config at all.
    packaged = Path(__file__).parent.parent
    for name in (COMPANIES_YAML, PROFILE_YAML):
        source = packaged / f"{name.stem}.example{name.suffix}"
        if name.exists() and not force:
            console.print(f"[dim]·[/] {name} already exists, leaving it alone")
        elif source.exists():
            shutil.copy(source, name)
            console.print(f"[green]✓[/] wrote {name} from {source.name}")
        else:
            console.print(f"[yellow]![/] {source.name} is missing; create {name} by hand")

    console.print("\nNext: [bold]jobhunter scan[/] to fetch openings.")


@app.command()
def resolve(
    from_csv: Path | None = typer.Option(
        None, "--from", help="CSV of companies. Needs a name column and a careers-URL column."
    ),
    stale: bool = typer.Option(
        False,
        "--stale",
        help="Re-check tracked companies whose board failed the last 3 scans. Reports only.",
    ),
    companies: Path = typer.Option(
        COMPANIES_YAML, "--companies", help="Targets YAML to append to."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report only, write nothing."),
    probe_slugs: bool = typer.Option(
        True,
        "--probe-slugs/--no-probe-slugs",
        help="When a careers URL fails, ask the ATSs directly whether they host that company.",
    ),
) -> None:
    """Fingerprint companies' careers pages to discover their ATS and board token."""
    if stale:
        # Tracked targets: re-fingerprinting finds where a dead board moved to,
        # but rewriting entries in a hand-curated YAML is left to the user, so
        # this mode never writes.
        _require(companies, "it lists the companies to re-check")
        db.init_db()
        with db.session_scope() as session:
            failing = set(db.persistent_failures(session))
        todo = [t for t in load_targets(companies) if t.name in failing]
        dry_run = True
        console.print(f"Re-checking [bold]{len(todo)}[/] boards that failed the last 3 scans")
        if not todo:
            return
    else:
        if from_csv is None or not from_csv.exists():
            console.print(f"[red]{from_csv or '--from or --stale'} not found.[/]")
            raise typer.Exit(1)

        try:
            candidates, skipped = load_company_csv(from_csv)
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from exc

        for reason in skipped:
            console.print(f"[yellow]skipped[/] {reason}")

        already = (
            {t.name.strip().lower() for t in load_targets(companies)}
            if companies.exists()
            else set()
        )
        todo = [t for t in candidates if t.name.strip().lower() not in already]
        console.print(
            f"{len(candidates)} in {from_csv.name} · [dim]{len(candidates) - len(todo)} already "
            f"tracked[/] · resolving [bold]{len(todo)}[/]"
            + (" [yellow](dry run)[/]" if dry_run else "")
        )
        if not todo:
            console.print("[green]Nothing new to resolve.[/]")
            return

    with _progress() as progress:
        task = progress.add_task("fingerprinting", total=len(todo))

        def tick(name: str) -> None:
            progress.update(task, description=f"fingerprinting [cyan]{name}[/]")
            progress.advance(task)

        result = asyncio.run(
            pipeline.run_resolve(
                todo,
                companies_path=companies,
                dry_run=dry_run,
                probe_slugs=probe_slugs,
                on_progress=tick,
            )
        )

    if stale:
        table = Table(title="Stale boards", header_style="bold")
        table.add_column("Company")
        table.add_column("Was")
        table.add_column("Now")
        for o in sorted(result.resolved + result.misses, key=lambda o: o.target.name):
            was = f"{o.target.ats}/{o.target.ats_token}"
            now = f"{o.ats}/{o.token}" if o.bucket == "resolved" else f"[dim]{o.detail}[/]"
            if now == was:
                # Name-keyed errors: a same-named sibling entry is the one failing.
                now = "[dim]answers now; check for a duplicate entry[/]"
            table.add_row(o.target.name, was, now)
        console.print(table)
        console.print(
            "[dim]Update moved boards in companies.yaml by hand; remove the ones with "
            "no new home.[/]"
        )
        return

    if result.resolved:
        table = Table(title="Resolved", header_style="bold")
        table.add_column("Company")
        table.add_column("ATS")
        table.add_column("Token")
        for outcome in sorted(result.resolved, key=lambda o: (o.ats or "", o.target.name)):
            table.add_row(outcome.target.name, outcome.ats or "?", outcome.token or "?")
        console.print(table)

    console.print(
        f"\n[green]{len(result.resolved)}[/] resolved {result.by_ats()} · "
        f"[yellow]{len(result.unsupported)}[/] unsupported ATS · "
        f"[yellow]{len(result.no_fingerprint)}[/] no fingerprint · "
        f"[red]{len(result.unreachable)}[/] unreachable"
    )

    if result.unsupported:
        # This tally is the answer to "which adapter should I write next".
        console.print(f"[dim]Missing adapters would unlock: {result.unsupported_by_ats()}[/]")

    if result.misses:
        report = Path("unresolved-companies.md")
        lines = [
            "# Companies not resolved",
            "",
            "Regenerated by `jobhunter resolve`. The ATS tally above is the backlog of which",
            "adapter to build next; see docs/sources.md.",
            "",
        ]
        for label, bucket in (
            ("Unsupported ATS", result.unsupported),
            ("No fingerprint found", result.no_fingerprint),
            ("Unreachable", result.unreachable),
        ):
            if not bucket:
                continue
            lines += [f"## {label} ({len(bucket)})", ""]
            lines += [
                f"- **{o.target.name}** — {o.detail}  \n  <{o.target.careers_url}>" for o in bucket
            ]
            lines.append("")
        if not dry_run:
            report.write_text("\n".join(lines) + "\n")
            console.print(f"[dim]Wrote {report} ({len(result.misses)} companies).[/]")

    if dry_run:
        console.print("[yellow]Dry run: companies.yaml was not touched.[/]")
    else:
        console.print(f"[green]✓[/] appended [bold]{result.added}[/] companies to {companies}")


@app.command()
def harvest(
    tokens_dir: Path = typer.Option(
        Path("data"), "--tokens-dir", help="Directory of <ats>_companies.json token lists."
    ),
    ats: str = typer.Option(
        "greenhouse,lever,ashby", "--ats", help="Comma-separated ATSs to sweep."
    ),
    companies: Path = typer.Option(
        COMPANIES_YAML, "--companies", help="Targets YAML to append to."
    ),
    profile_path: Path = typer.Option(
        PROFILE_YAML, "--profile", help="Profile whose titles decide relevance."
    ),
    min_relevant: int = typer.Option(
        1,
        "--min-relevant",
        help="Keep a board with at least this many India roles matching your titles.",
    ),
    min_india_jobs: int = typer.Option(
        8,
        "--min-india-jobs",
        help="Or keep it on India volume alone, for a presence worth watching even with no match today.",
    ),
    limit: int = typer.Option(
        0, "--limit", help="Probe only the first N tokens per ATS (0 = all)."
    ),
    state: Path = typer.Option(
        Path(".harvest-state.jsonl"), "--state", help="Resume log. Delete it to start over."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report only, write nothing."),
    from_hn: bool = typer.Option(
        False,
        "--from-hn",
        help="Probe the boards of companies in Hacker News's job posts (YC startups) "
        "instead of the token lists.",
    ),
) -> None:
    """Probe published ATS board tokens and add the companies that hire in India."""
    if not profile_path.exists():
        console.print(f"[red]{profile_path} not found.[/] Run [bold]jobhunter init[/] first.")
        raise typer.Exit(1)
    profile = load_profile(profile_path)

    names = [a.strip().lower() for a in ats.split(",") if a.strip()]
    if from_hn:
        posts, tokens = asyncio.run(pipeline.hn_board_tokens())
        tokens = {k: v for k, v in tokens.items() if k in names}
        console.print(
            f"{posts} Hacker News job posts · {sum(map(len, tokens.values()))} boards found"
        )
        if not tokens:
            return
    else:
        tokens = harvest_module.load_tokens(tokens_dir, names)
    if not tokens:
        console.print(
            f"[red]No token lists found in {tokens_dir}.[/] Expected files like "
            "[bold]greenhouse_companies.json[/] (a flat JSON array of board tokens)."
        )
        raise typer.Exit(1)

    total = sum(len(v[: limit or None]) for v in tokens.values())
    console.print(
        " · ".join(f"{k} [bold]{len(v[: limit or None])}[/]" for k, v in sorted(tokens.items()))
        + f" · [bold]{total}[/] boards to probe"
        + (" [yellow](dry run)[/]" if dry_run else "")
    )
    console.print(
        f"[dim]~{total // max(len(tokens), 1) // 60} min per ATS at "
        f"{settings.requests_per_second}/s; they run in parallel. Safe to interrupt — "
        f"progress resumes from {state}.[/]"
    )

    with _progress() as progress:
        task = progress.add_task("probing", total=total)
        matching: list[str] = []

        def tick(probe: harvest_module.Probe) -> None:
            if probe.relevant_india_jobs:
                matching.append(probe.token)
                progress.update(
                    task, description=f"probing · [green]{len(matching)} with a role for you[/]"
                )
            progress.advance(task)

        result = asyncio.run(
            harvest_module.run_harvest(
                tokens,
                companies_path=companies,
                state_path=state,
                profile=profile,
                min_relevant=min_relevant,
                min_india_jobs=min_india_jobs,
                limit=limit or None,
                dry_run=dry_run,
                on_progress=tick,
            )
        )

    table = Table(title="Sweep", header_style="bold")
    table.add_column("ATS")
    table.add_column("Probed", justify="right")
    table.add_column("Live", justify="right")
    table.add_column("Hiring in India", justify="right")
    table.add_column("Matching your titles", justify="right")
    for name, row in sorted(result.by_ats().items()):
        table.add_row(
            name, str(row["probed"]), str(row["live"]), str(row["india"]), str(row["relevant"])
        )
    console.print(table)

    hits = result.hits(min_relevant=min_relevant, min_india_jobs=min_india_jobs)
    if hits:
        top = Table(title=f"Best boards (of {len(hits)} kept)", header_style="bold")
        top.add_column("Company")
        top.add_column("ATS")
        top.add_column("Token")
        top.add_column("Matching", justify="right")
        top.add_column("India jobs", justify="right")
        for probe in sorted(hits, key=lambda p: (-p.relevant_india_jobs, -p.india_jobs))[:25]:
            top.add_row(
                probe.name or probe.token,
                probe.ats,
                probe.token,
                str(probe.relevant_india_jobs),
                str(probe.india_jobs),
            )
        console.print(top)

    on_relevance = sum(1 for p in hits if p.relevant_india_jobs >= min_relevant)
    console.print(
        f"\n[green]{len(result.live)}[/] live boards of {len(result.probes)} probed · "
        f"[green]{len(hits)}[/] kept "
        f"([bold]{on_relevance}[/] with >= {min_relevant} role matching your titles, "
        f"{len(hits) - on_relevance} on India volume >= {min_india_jobs}) · "
        f"[dim]{result.skipped_known} already tracked, {result.resumed} from the resume log[/]"
    )
    if dry_run:
        console.print(
            f"[yellow]Dry run: {companies} untouched and nothing written to {state}.[/] "
            f"A full run would add [bold]{len(hits)}[/] companies."
        )
    else:
        console.print(f"[green]✓[/] appended [bold]{result.added}[/] companies to {companies}")
        console.print("\nNext: [bold]jobhunter scan[/] — which also verifies the new tokens.")


@app.command()
def scan(
    companies: Path = typer.Option(COMPANIES_YAML, "--companies", help="Targets YAML."),
    sources: str = typer.Option(
        "", "--sources", help="Only scan targets on these comma-separated ATSs (default: all)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Fetch but write nothing."),
) -> None:
    """Fetch jobs from every target in companies.yaml."""
    _require(companies, "it lists the companies to watch")
    targets = load_targets(companies)
    if sources:
        wanted = {s.strip().lower() for s in sources.split(",") if s.strip()}
        targets = [t for t in targets if (t.ats or "").lower() in wanted]
    paused = sum(t.paused for t in targets)
    targets = [t for t in targets if not t.paused]
    if not targets:
        console.print(
            "[yellow]No companies to scan[/]" + (f" ({paused} paused)." if paused else ".")
        )
        raise typer.Exit(1)
    if paused:
        console.print(f"[dim]Skipping {paused} paused targets (paused: true in {companies}).[/]")

    db.init_db()
    console.print(
        f"Scanning [bold]{len(targets)}[/] targets at "
        f"{settings.requests_per_second} req/sec per host"
        + (" [yellow](dry run)[/]" if dry_run else "")
    )

    # Open the run row *before* fetching. Created afterwards, its started_at
    # lands milliseconds after the last job insert, and `--since last-scan` then
    # matches nothing — silently reporting "no new jobs" for a scan that found
    # hundreds.
    # Only a scan of every target may close what it did not see, or count as one
    # of the scans that history (closing, repeat failures) is judged by. A
    # 15-second FreeHire-only scan on 2026-12-01 did, and kept two-week-dead
    # postings on the 2026-12-13 shortlist.
    full = not sources and companies.resolve() == COMPANIES_YAML.resolve()
    run_id = _open_run("scan" if full else "scan-partial", dry_run)

    with _progress() as progress:
        task = progress.add_task("scanning", total=len(targets))

        def tick(name: str) -> None:
            progress.update(task, description=f"scanning [cyan]{name}[/]")
            progress.advance(task)

        result = asyncio.run(
            pipeline.run_scan(
                targets,
                dry_run=dry_run,
                sweep_unseen=full,
                profile=load_profile(PROFILE_YAML) if PROFILE_YAML.exists() else None,
                on_progress=tick,
            )
        )

    _close_run(run_id, jobs_seen=result.jobs_seen, jobs_new=result.jobs_new, errors=result.errors)

    table = Table(title="Scan results", header_style="bold")
    table.add_column("Company")
    table.add_column("Seen", justify="right")
    table.add_column("New", justify="right")
    table.add_column("Closed", justify="right")
    for name, stats in result.per_company.items():
        if "error" in stats:
            table.add_row(name, "[red]—[/]", "[red]—[/]", f"[red]{stats['error'][:44]}[/]")
        else:
            table.add_row(name, str(stats["seen"]), str(stats["new"]), str(stats["closed"]))
    console.print(table)
    console.print(
        f"[bold]{result.jobs_seen}[/] seen · [green]{result.jobs_new}[/] new · "
        f"{result.jobs_closed} closed · [red]{len(result.errors)}[/] failed"
    )
    if result.errors:
        console.print("[dim]Failures are recorded in runs.errors and did not stop the scan.[/]")
    if run_id is not None:
        with db.session_scope() as session:
            failing = db.persistent_failures(session)
        if failing:
            console.print(
                f"[yellow]{len(failing)} boards failed the last 3 scans:[/] {', '.join(failing)}"
                "\n[dim]Find where they moved: [bold]jobhunter resolve --stale[/][/]"
            )
    console.print("\nNext: [bold]jobhunter score[/]")


@app.command()
def score(
    profile_path: Path = typer.Option(PROFILE_YAML, "--profile", help="Profile YAML."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Score but write nothing."),
) -> None:
    """Rescore every open job against profile.yaml."""
    _require(profile_path, "it defines what you are looking for")
    profile = load_profile(profile_path)
    db.init_db()

    summary = pipeline.run_score(profile, dry_run=dry_run)

    table = Table(title="Score distribution", header_style="bold")
    table.add_column("Band")
    table.add_column("Jobs", justify="right")
    for band, count in summary["buckets"].items():
        table.add_row(band, str(count))
    console.print(table)
    console.print(
        f"[bold]{summary['scored']}[/] scored · "
        f"[yellow]{summary['disqualified']}[/] hard-zeroed "
        "(excluded title, too many years, a language or a clearance; see `jobhunter audit`)"
    )

    console.print(f"\nNext: [bold]jobhunter list --min-score {profile.min_score}[/]")


@app.command()
def gaps(
    profile_path: Path = typer.Option(PROFILE_YAML, "--profile", help="Profile YAML."),
    min_score: int = typer.Option(50, "--min-score", help="Same cut as the shortlist."),
    top: int = typer.Option(25, "--top", help="How many skills to show."),
) -> None:
    """Skills the jobs that fit you ask for and profile.yaml does not list."""
    _require(profile_path, "its skills are what is subtracted")
    profile = load_profile(profile_path)
    db.init_db()

    read, found = pipeline.run_gaps(profile, min_score)
    if not read:
        console.print(f"No open jobs scoring {min_score}+ with a description. Run scan and score.")
        return
    table = Table(
        title=f"Skills asked for by {read} roles scoring {min_score}+, not in your profile",
        header_style="bold",
    )
    table.add_column("Skill")
    table.add_column("Roles", justify="right")
    table.add_column("Share", justify="right")
    for skill, count in found[:top]:
        table.add_row(skill, str(count), f"{count / read:.0%}")
    console.print(table)
    console.print(
        "[dim]Have one already? Add it to nice_to_have_keywords in profile.yaml "
        "and it scores, and leaves this list.[/]"
    )


@app.command()
def audit(
    profile_path: Path = typer.Option(PROFILE_YAML, "--profile", help="Profile YAML."),
    examples: int = typer.Option(3, "--examples", help="Best zeroed postings to show per rule."),
) -> None:
    """What each hard rule zeroed, and what it cost. Writes nothing.

    Every zeroed posting is re-scored with the hard rules off. "Would pass" is
    how many of them would otherwise reach min_score: those are what a rule
    actually keeps out of your shortlist, and the ones worth reading.
    """
    _require(profile_path, "it defines the rules being audited")
    profile = load_profile(profile_path)
    db.init_db()
    audits = pipeline.run_filter_audit(profile, examples=examples)

    table = Table(title="Hard rules, by what they cost", header_style="bold")
    table.add_column("Rule")
    table.add_column("Zeroed", justify="right")
    table.add_column(f"Would pass (≥{profile.min_score})", justify="right")
    table.add_column("Best of what it zeroed")
    for a in audits:
        best = "\n".join(
            f"{score:>3}  {title[:48]} — {company[:24]}" for score, title, company in a.examples
        )
        table.add_row(a.rule, str(a.zeroed), str(a.would_pass), best)
    console.print(table)

    fired = {a.rule for a in audits}
    idle = [k for k in profile.exclude_keywords if f"exclude_keyword:{k}" not in fired]
    if idle:
        console.print(
            f"[dim]Exclude keywords that decided nothing (unmatched, or always beaten by an "
            f"earlier one): {', '.join(idle)}[/]"
        )
    console.print(
        f"[bold]{sum(a.zeroed for a in audits)}[/] zeroed · "
        f"[yellow]{sum(a.would_pass for a in audits)}[/] of them would otherwise pass"
    )


@app.command()
def contacts(
    companies: Path = typer.Option(COMPANIES_YAML, "--companies", help="Targets YAML."),
    verify: bool = typer.Option(
        False, "--verify", help="Enable SMTP verification (off by default; see docs/compliance.md)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Resolve but write nothing."),
    min_score: int | None = typer.Option(
        None, "--min-score", help="Only companies with an open job scoring at least this."
    ),
) -> None:
    """Resolve a hiring contact for companies with open jobs."""
    _require(companies, "it lists the companies to watch")
    targets = load_targets(companies)
    db.init_db()

    if verify:
        console.print(
            "[yellow]SMTP verification enabled.[/] Probes are serial, delayed and capped, "
            "and never issue DATA. Set a real smtp_helo_host you control."
        )

    # Recorded like a scan, so the database can say whether discovery ever ran
    # and what it found -- without this a run leaves no trace at all.
    run_id = _open_run("contacts", dry_run)

    with _progress() as progress:
        # The company list comes from the database, so its size is not known here.
        task = progress.add_task("resolving", total=None)

        def tick(name: str) -> None:
            progress.update(task, description=f"resolving [cyan]{name}[/]")
            progress.advance(task)

        result = asyncio.run(
            pipeline.run_contacts(
                targets,
                dry_run=dry_run,
                verify_emails=verify or None,
                min_score=min_score,
                on_progress=tick,
            )
        )

    _close_run(run_id, contacts_found=result.contacts_found, errors=result.errors)

    table = Table(title="Contacts", header_style="bold")
    table.add_column("Company")
    table.add_column("Best contact")
    table.add_column("Conf", justify="right")
    table.add_column("How")
    for name, stats in result.per_company.items():
        if stats.get("found"):
            table.add_row(name, stats["best"], f"{stats['confidence']:.2f}", stats["method"])
    if table.row_count:
        console.print(table)

    console.print(
        f"[bold]{result.companies_checked}[/] companies · "
        f"[green]{result.contacts_found}[/] contacts · "
        f"{len(result.companies_without_contact)} with none"
    )
    if result.companies_without_contact:
        # An honest "no contact" is a useful answer; a guess dressed up is not.
        console.print(
            "[dim]No contact found (apply through the posting): "
            + ", ".join(result.companies_without_contact[:12])
            + "[/]"
        )
    console.print("\nNext: [bold]jobhunter export jobs.xlsx[/]")


@app.command()
def purge(
    email: str = typer.Option(..., "--email", help="Address to erase and suppress."),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt."),
) -> None:
    """GDPR erasure: delete a contact and never rediscover it."""
    db.init_db()
    if not yes:
        typer.confirm(
            f"Hard-delete every row for {email} and suppress future rediscovery?", abort=True
        )
    with db.session_scope() as session:
        deleted = db.purge_contact(session, email)
    console.print(
        f"[green]✓[/] deleted [bold]{deleted}[/] contact row(s) and suppressed {email}.\n"
        "[dim]The suppression list stores a hash, not the address, so honouring the "
        "request does not require retaining the data.[/]"
    )


@app.command()
def recheck(
    min_score: int = typer.Option(
        50, "--min-score", help="Only recheck jobs at or above this score."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report only, close nothing."),
) -> None:
    """Close FreeHire jobs that FreeHire has closed since the scan. Run before export."""
    db.init_db()
    with console.status("asking FreeHire about each job…"):
        result = asyncio.run(pipeline.run_recheck(min_score, dry_run=dry_run))
    verb = "would close" if dry_run else "closed"
    console.print(
        f"checked {result['checked']:,} FreeHire jobs · {verb} [bold]{result['closed']:,}[/]"
        + (f" · [yellow]{result['failed']} failed[/]" if result["failed"] else "")
    )


@app.command()
def prune(
    closed_before: str = typer.Option(
        "30d",
        "--closed-before",
        help="Delete postings closed longer ago than this: 30d, 8w, a date.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count only, delete nothing."),
) -> None:
    """Delete long-closed postings and shrink the database file."""
    db.init_db()
    try:
        cutoff = pipeline.resolve_since(closed_before)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if cutoff is None:
        raise typer.BadParameter(f"no cutoff for {closed_before!r}")
    with db.session_scope() as session:
        count = db.prune_closed_jobs(session, cutoff, dry_run=dry_run)
    if dry_run:
        console.print(
            f"[yellow]dry run[/] would delete [bold]{count:,}[/] postings closed before {cutoff:%Y-%m-%d}."
        )
        return
    console.print(
        f"[green]✓[/] deleted [bold]{count:,}[/] postings closed before {cutoff:%Y-%m-%d}; compacting…"
    )
    db.vacuum()
    console.print("[green]✓[/] done.")


@app.command(name="list")
def list_jobs(
    min_score: int = typer.Option(0, "--min-score", help="Only jobs at or above this score."),
    limit: int = typer.Option(30, "--limit", help="Rows to show."),
    company: str | None = typer.Option(None, "--company", help="Filter by company name."),
    include_closed: bool = typer.Option(False, "--include-closed"),
    show_why: bool = typer.Option(False, "--why", help="Show the score breakdown."),
    since: str | None = typer.Option(
        None, "--since", help="Only jobs first seen since: 7d, 24h, 2w, last-scan, or a date."
    ),
    posted_within: str | None = typer.Option(
        None, "--posted-within", help="Only jobs the company posted within: 7d, 30d, a date."
    ),
    location: list[str] = typer.Option(
        None,
        "--location",
        help="Only jobs here, or remote. Repeatable. Aliases Bengaluru/Bangalore.",
    ),
) -> None:
    """Show scored openings, best first."""
    db.init_db()
    try:
        since_at = pipeline.resolve_since(since)
        posted_at = pipeline.resolve_since(posted_within)
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    with db.session_scope() as session:
        query = (
            select(Job, Company)
            .join(Company, Job.company_id == Company.id)
            .where(Job.id.not_in(select(Application.job_id)))
            .order_by(Job.fit_score.desc().nullslast(), Job.first_seen.desc())
        )
        if not include_closed:
            query = query.where(Job.closed_at.is_(None))
        if min_score:
            query = query.where(Job.fit_score >= min_score)
        if company:
            query = query.where(Company.name.ilike(f"%{company}%"))
        if since_at is not None:
            query = query.where(Job.first_seen >= since_at)
        if posted_at is not None:
            query = query.where(Job.posted_at >= posted_at)
        rows = session.execute(query).all()

    if location:
        rows = [
            (j, c)
            for j, c in rows
            if matches_location(j.location, j.remote, list(location), j.description)
        ]
    rows = rows[:limit]

    if not rows:
        console.print("[yellow]No jobs match.[/] Try a lower --min-score, or run scan/score first.")
        return

    table = Table(header_style="bold", show_lines=show_why)
    table.add_column("Score", justify="right")
    table.add_column("Company")
    table.add_column("Title")
    table.add_column("Location")
    table.add_column("Level")
    if show_why:
        table.add_column("Why")
    for job, comp in rows:
        colour = (
            "green"
            if (job.fit_score or 0) >= 70
            else "yellow"
            if (job.fit_score or 0) >= 50
            else "dim"
        )
        cells = [
            f"[{colour}]{job.fit_score if job.fit_score is not None else '—'}[/]",
            comp.name,
            job.title[:58],
            (job.location or "—")[:24],
            job.seniority or "—",
        ]
        if show_why:
            cells.append("\n".join((job.fit_reasons or {}).get("reasons") or []))
        table.add_row(*cells)
    console.print(table)
    console.print(f"[dim]{len(rows)} shown. Add --why to see how each score was built.[/]")


@app.command()
def export(
    path: Path = typer.Argument(..., help="Output file: .xlsx or .csv"),
    min_score: int = typer.Option(0, "--min-score"),
    include_closed: bool = typer.Option(False, "--include-closed"),
    since: str | None = typer.Option(
        None, "--since", help="Only jobs first seen since: 7d, 24h, 2w, last-scan, or a date."
    ),
    posted_within: str | None = typer.Option(
        None, "--posted-within", help="Only jobs the company posted within: 7d, 30d, a date."
    ),
    location: list[str] = typer.Option(
        None, "--location", help="Only jobs here, or remote. Repeatable."
    ),
    reachable: bool = typer.Option(
        False, "--reachable", help="Only jobs in profile.yaml's locations (the scorer's gate)."
    ),
    collapse: bool = typer.Option(
        False, "--collapse", help="One row per company and role, with a count and the other places."
    ),
    to_sheets: bool = typer.Option(
        False, "--to-sheets", help="Also upload the file to Google Drive as a Sheet."
    ),
    sheet_title: str | None = typer.Option(
        None, "--sheet-title", help="Name of the Sheet. Defaults to the filename."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report the row count, write nothing."),
) -> None:
    """Export one row per job with its best contact.

    For a shortlist: --min-score 50 --reachable --collapse.
    """
    db.init_db()
    places = list(location or [])
    if reachable:
        _require(PROFILE_YAML, "--reachable reads its locations")
        places += load_profile(PROFILE_YAML).locations
    try:
        filters = {
            "since": pipeline.resolve_since(since),
            "posted_within": pipeline.resolve_since(posted_within),
            "location": places or None,
            "collapse": collapse,
        }
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc

    if dry_run:
        rows = export_module.collect_rows(
            min_score=min_score, include_closed=include_closed, **filters
        )
        console.print(f"[yellow](dry run)[/] would write {len(rows)} rows to {path}")
        if to_sheets:
            console.print("[yellow](dry run)[/] would upload it to Google Drive as a Sheet")
        return
    try:
        count = export_module.export(
            path, min_score=min_score, include_closed=include_closed, **filters
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    console.print(f"[green]✓[/] wrote [bold]{count}[/] rows to {path}")

    if to_sheets:
        try:
            url = export_module.upload_to_sheets(path, title=sheet_title)
        except (RuntimeError, ValueError, FileNotFoundError) as exc:
            # The file is already on disk, so this is a partial success, not a
            # failed export. Say so and keep the non-zero exit for scripts.
            console.print(f"[red]upload failed:[/] {exc}")
            console.print(f"[dim]{path} is still on disk; drag it into Drive to convert it.[/]")
            raise typer.Exit(1) from exc
        console.print(f"[green]✓[/] Sheet: [link={url}]{url}[/link]")


@app.command()
def stats() -> None:
    """A quick look at what is in the database."""
    db.init_db()
    with db.session_scope() as session:
        companies = session.scalar(select(func.count()).select_from(Company)) or 0
        total = session.scalar(select(func.count()).select_from(Job)) or 0
        open_jobs = (
            session.scalar(select(func.count()).select_from(Job).where(Job.closed_at.is_(None)))
            or 0
        )
        scored = (
            session.scalar(select(func.count()).select_from(Job).where(Job.fit_score.is_not(None)))
            or 0
        )
    table = Table(header_style="bold")
    table.add_column("Metric")
    table.add_column("Count", justify="right")
    for label, value in (
        ("Companies", companies),
        ("Jobs (all time)", total),
        ("Jobs open", open_jobs),
        ("Jobs scored", scored),
    ):
        table.add_row(label, str(value))
    console.print(table)


@app.command(name="import-contacts")
def import_contacts_cmd(
    path: Path = typer.Argument(..., metavar="<csv>", help="CSV of HR contacts you researched."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would change, write nothing."
    ),
) -> None:
    """Import hand-researched HR contacts from a CSV.

    Columns are matched by name, so `Company`/`Employer` and `Email`/`HR Email`
    all work. `source_url` is required on every row: see docs/compliance.md.
    """
    _require(path, "it holds the contacts to import")
    from .contacts.importer import import_contacts, load_contact_csv

    rows, skipped = load_contact_csv(path)
    for reason in skipped:
        console.print(f"[yellow]skipped[/] {reason}")
    if not rows:
        console.print("[red]Nothing to import.[/] Check the column names and try again.")
        raise typer.Exit(1)

    db.init_db()
    with db.session_scope() as session:
        report = import_contacts(session, rows, dry_run=dry_run)
        if dry_run:
            session.rollback()

    for reason in report.reasons:
        console.print(f"[yellow]skipped[/] {reason}")
    console.print(
        f"[bold]{len(rows)}[/] rows · [green]{report.added}[/] added · "
        f"{report.updated} updated · {report.skipped + len(skipped)} skipped"
        + (f" · {report.new_companies} new companies" if report.new_companies else "")
    )
    if dry_run:
        console.print("[dim]Dry run — nothing written.[/]")
    else:
        console.print("\nNext: [bold]jobhunter outreach preview[/] to read what would go out.")


@app.command()
def mark(
    urls: list[str] = typer.Argument(..., help="Job URLs, as in the shortlist's url column."),
    skip: bool = typer.Option(False, "--skip", help="Not interested, rather than applied."),
) -> None:
    """Record jobs you applied to (or skipped) anywhere, so list and export stop showing them."""
    from . import apply as apply_module

    status = "skipped" if skip else "submitted"
    db.init_db()
    with db.session_scope() as session:
        for url in urls:
            jobs = session.scalars(select(Job).where(Job.url == url.strip())).all()
            for job in jobs:
                apply_module.record(session, job.id, status)
            if jobs:
                console.print(f"[green]✓[/] {status}: {jobs[0].title} ({url})")
            else:
                console.print(f"[red]no job with this URL:[/] {url}")


@app.command()
def apply(
    limit: int = typer.Option(10, "--limit", help="At most this many forms this session."),
    min_score: int | None = typer.Option(
        None, "--min-score", help="Override profile.yaml's min_score."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the queue; open no browser."),
) -> None:
    """Fill application forms in a visible browser. You review and press Submit."""
    from . import apply as apply_module

    profile = _load_profile_or_exit()
    db.init_db()
    with db.session_scope() as session:
        jobs = apply_module.queue(session, profile, limit=limit, min_score=min_score)
        stored = apply_module.stored_answers(session)
    if not jobs:
        console.print(
            "[yellow]Nothing to fill.[/] Either today's cap of "
            f"{apply_module.DAILY_APPLY_CAP} is used, or no open Greenhouse, Lever or Ashby "
            "job is left that you have not already submitted or skipped."
        )
        return

    table = Table(title="Application queue", header_style="bold")
    for column in ("Score", "Company", "Role"):
        table.add_column(column)
    for job in jobs:
        table.add_row(str(job.score), job.company, job.title)
    console.print(table)
    if dry_run:
        return

    choices = {"s": "submitted", "k": "skipped", "n": "next", "q": "quit"}

    def decide(job, filled: int, left: int) -> str:
        console.print(
            f"\n[bold]{job.company}[/] — {job.title}\n"
            f"  filled [green]{filled}[/] fields · [red]{left}[/] required still empty "
            "(outlined in red). Review everything, answer the rest, then press Submit "
            "in the browser yourself."
        )
        answer = (
            typer.prompt(
                "  [s]ubmitted · s[k]ip for good · [n]ext, ask again later · [q]uit",
                default="n",
            )
            .strip()
            .lower()[:1]
        )
        return choices.get(answer, "next")

    def on_record(job, status: str) -> None:
        with db.session_scope() as session:
            apply_module.record(session, job.job_id, status)

    def on_form(job, answered, unanswered) -> None:
        with db.session_scope() as session:
            kept = apply_module.remember(session, profile, job.url, answered, unanswered)
        if kept:
            console.print(f"  [dim]remembered {kept} question(s) — see `jobhunter questions`[/]")

    try:
        apply_module.run(profile, jobs, decide, on_record, on_form, stored)
    except ImportError:
        console.print(
            "[red]Playwright is not installed.[/] Run: "
            "[bold]uv sync --extra spa && uv run playwright install chromium[/]"
        )
        raise typer.Exit(1) from None


@app.command()
def questions(
    unanswered: bool = typer.Option(
        False, "--unanswered", help="Only questions you have never answered."
    ),
) -> None:
    """Extra questions met on application forms, and the answers you gave."""
    from sqlalchemy import select

    from .models import FormQuestion

    db.init_db()
    with db.session_scope() as session:
        query = select(FormQuestion).order_by(FormQuestion.times_seen.desc(), FormQuestion.label)
        if unanswered:
            query = query.where(FormQuestion.answer.is_(None))
        rows = session.scalars(query).all()
        table = Table(title="Application questions", header_style="bold")
        table.add_column("Seen", justify="right")
        table.add_column("Question")
        table.add_column("Your answer")
        for row in rows:
            answer = row.answer or "[red]— not answered yet[/]"
            if row.answer and row.multiline:
                answer = "[dim](long answer, never reused)[/] " + row.answer[:60]
            table.add_row(str(row.times_seen), row.label, answer[:80])
    if not rows:
        console.print("[dim]None yet: `jobhunter apply` records them as you fill forms.[/]")
        return
    console.print(table)
    console.print(
        "[dim]Single-line answers are typed into the same question on later forms. "
        "To use one everywhere it is phrased differently, add it to `answers:` in profile.yaml.[/]"
    )


outreach_app = typer.Typer(
    add_completion=False,
    help="Draft and send job applications. Read docs/compliance.md before enabling the cron.",
)
app.add_typer(outreach_app, name="outreach")


def _load_profile_or_exit() -> object:
    _require(PROFILE_YAML, "it holds your profile and applicant details")
    profile = load_profile(PROFILE_YAML)
    missing = profile.applicant.is_complete()
    if missing:
        console.print(
            f"[red]profile.yaml is missing applicant fields:[/] {', '.join(missing)}.\n"
            "Every message names a real person with a real reply path and attaches a CV; "
            "the sender will not run without them."
        )
        raise typer.Exit(1)
    return profile


@outreach_app.command()
def preview(
    limit: int = typer.Option(5, "--limit", help="How many messages to render."),
    min_score: int | None = typer.Option(None, "--min-score", help="Override the profile's floor."),
    speculative: bool = typer.Option(
        True,
        "--speculative/--no-speculative",
        help="Include notes to companies hiring with nothing that matches.",
    ),
) -> None:
    """Render the messages that would go out. Writes nothing, sends nothing."""
    from .outreach import policy
    from .outreach.drafter import Refusal, draft_for, draft_speculative

    profile = _load_profile_or_exit()
    db.init_db()
    with db.session_scope() as session:
        threshold = profile.min_score if min_score is None else min_score
        batch = policy.candidates(
            session, min_score=threshold, limit=limit, locations=profile.locations
        )
        if speculative and len(batch) < limit:
            batch = batch + policy.speculative_candidates(
                session,
                profile,
                min_score=threshold,
                limit=limit - len(batch),
                exclude_companies={c.company.id for c in batch},
            )
        if not batch:
            console.print(
                "[yellow]No eligible candidates.[/] Either no company with an open job has a "
                "contact yet, or everything is inside a cooldown. Try "
                "[bold]jobhunter outreach status[/]."
            )
            return
        for candidate in batch:
            if candidate.kind == "speculative":
                result = draft_speculative(
                    candidate.contact, candidate.company, candidate.evidence, profile
                )
                console.rule(f"[yellow]speculative[/] · {candidate.company.name}")
            else:
                result = draft_for(candidate.job, candidate.contact, candidate.company, profile)
                console.rule(f"{candidate.company.name} — {candidate.job.title}")
            if isinstance(result, Refusal):
                console.print(f"[yellow]refused:[/] {result.reason}")
                continue
            console.print(f"[dim]To:[/] {candidate.contact.email}")
            console.print(f"[dim]Subject:[/] {result.subject}\n")
            console.print(result.body)
        session.rollback()


@outreach_app.command()
def status() -> None:
    """What has been sent, what is left in today's budget, what is cooling down."""
    from .models import Contact, Outreach
    from .outreach import policy

    db.init_db()
    with db.session_scope() as session:
        sent_24h = policy.sent_recently(session)
        cap = policy.daily_cap()
        total_sent = (
            session.scalar(
                select(func.count()).select_from(Outreach).where(Outreach.status == "sent")
            )
            or 0
        )
        failed = (
            session.scalar(
                select(func.count()).select_from(Outreach).where(Outreach.status == "failed")
            )
            or 0
        )

        table = Table(title="Outreach", header_style="bold")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Sent, last 24h", f"{sent_24h} / {cap}")
        table.add_row("Remaining now", str(max(0, cap - sent_24h)))
        table.add_row("Sent, all time", str(total_sent))
        table.add_row("Failed", str(failed))
        table.add_row("Contact cooldown", f"{settings.contact_cooldown_days}d")
        table.add_row("Company cooldown", f"{settings.company_cooldown_days}d")
        console.print(table)

        recent = session.execute(
            select(Outreach.sent_at, Contact.email, Outreach.subject)
            .join(Contact, Contact.id == Outreach.contact_id)
            .where(Outreach.status == "sent")
            .order_by(Outreach.sent_at.desc())
            .limit(10)
        ).all()
        if recent:
            log_table = Table(title="Most recent", header_style="bold")
            log_table.add_column("When")
            log_table.add_column("To")
            log_table.add_column("Subject")
            for when, email, subject in recent:
                log_table.add_row(str(when)[:16], email, subject[:60])
            console.print(log_table)


@outreach_app.command()
def run(
    limit: int | None = typer.Option(None, "--limit", help="Cap this run below the daily budget."),
    min_score: int | None = typer.Option(None, "--min-score", help="Override the profile's floor."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Decide everything, send nothing."),
    confirm_first_run: bool = typer.Option(
        False, "--confirm-first-run", help="Required once, before the first message ever sent."
    ),
    no_pause: bool = typer.Option(
        False, "--no-pause", help="Skip the gap between sends. For testing only."
    ),
    speculative: bool = typer.Option(
        True,
        "--speculative/--no-speculative",
        help="Also write to companies hiring with nothing that matches your profile.",
    ),
) -> None:
    """Draft and send today's applications. This is the scheduler's entry point."""
    from .models import Outreach
    from .outreach.sender import build_transport, send_batch

    profile = _load_profile_or_exit()
    db.init_db()

    with db.session_scope() as session:
        ever_sent = (
            session.scalar(
                select(func.count()).select_from(Outreach).where(Outreach.status == "sent")
            )
            or 0
        )

    if ever_sent == 0 and not dry_run and not confirm_first_run:
        console.print(
            "[yellow]This would be the first mail this tool has ever sent.[/]\n"
            "Read what is about to go out first:\n\n"
            "    [bold]jobhunter outreach preview[/]\n\n"
            "then re-run with [bold]--confirm-first-run[/]. Asked once, never again — "
            "a template mistake reaches real people and cannot be recalled."
        )
        raise typer.Exit(1)

    transport = None
    if not dry_run:
        try:
            transport = build_transport()
        except RuntimeError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from exc

    with db.session_scope() as session:
        report = send_batch(
            session,
            profile=profile,
            transport=transport,
            limit=limit,
            min_score=min_score,
            dry_run=dry_run,
            pause=not no_pause,
            speculative=speculative,
        )
        if dry_run:
            session.rollback()

    for reason in report.reasons[:20]:
        console.print(f"[dim]·[/] {reason}")
    console.print(
        f"[bold]{report.drafted}[/] drafted · [green]{report.sent}[/] sent · "
        f"{report.skipped} skipped · [red]{report.failed}[/] failed"
        + (f" · {report.speculative} speculative" if report.speculative else "")
    )
    if dry_run:
        console.print("[dim]Dry run — nothing sent, nothing written.[/]")


if __name__ == "__main__":
    app()
