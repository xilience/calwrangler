"""Command-line interface for CalWrangler (single-binary server, one-shot sync, preview, discover)."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path

import httpx
import typer
import uvicorn
from rich.console import Console
from rich.table import Table
from rich.text import Text

from calwrangler import __version__
from calwrangler.config import (
    AppConfig,
    ConfigStore,
    DedupeConfig,
    FilterConfig,
    FilterRule,
    SourceConfig,
    TransformConfig,
)
from calwrangler.engine import SyncEngine
from calwrangler.notifier import send_test_notification
from calwrangler.resolvers import (
    discover_feeds_from_html,
    extract_google_embed_info,
    is_google_embed_url,
)
from calwrangler.state import StateStore
from calwrangler.verify import FieldComparison, inspect_destination_ics, run_verify
from calwrangler.web.app import create_app

app = typer.Typer(
    name="calwrangler",
    help="Tame unruly ICS, Google Calendar embed, JSON, and web calendars into clean categorized calendars.",
    no_args_is_help=True,
)
notify_app = typer.Typer(
    name="notify",
    help="Inspect and test Apprise change-digest notifications.",
    no_args_is_help=True,
)
app.add_typer(notify_app, name="notify")
console = Console()


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


@app.command()
def version() -> None:
    """Print CalWrangler version."""
    console.print(f"CalWrangler v{__version__}")


@app.command()
def serve(
    config: Path = typer.Option(
        Path(os.environ.get("CALWRANGLER_CONFIG", "./config.yaml")),
        "--config",
        "-c",
        help="Path to YAML configuration file.",
    ),
    db: Path | None = typer.Option(
        None,
        "--db",
        help="Optional override for SQLite database path.",
    ),
    host: str = typer.Option(
        os.environ.get("CALWRANGLER_HOST", "0.0.0.0"),
        "--host",
        help="Bind host for the Web UI and API.",
    ),
    port: int = typer.Option(
        int(os.environ.get("CALWRANGLER_PORT", "8080")),
        "--port",
        "-p",
        help="Bind port for the Web UI and API.",
    ),
    no_scheduler: bool = typer.Option(
        False,
        "--no-scheduler",
        help="Disable background periodic sync scheduler (manual/API triggers only).",
    ),
    read_only: bool = typer.Option(
        False,
        "--read-only",
        help="Prevent editing config.yaml via the Web UI.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Start the CalWrangler Web UI, cleaned .ics feed server, and periodic sync scheduler."""
    _configure_logging(verbose)
    fastapi_app = create_app(
        config_path=config,
        db_path=db,
        enable_scheduler=not no_scheduler,
        read_only_config=True if read_only else None,
    )
    console.print(f"[bold cyan]CalWrangler v{__version__}[/bold cyan] listening on http://{host}:{port}")
    uvicorn.run(fastapi_app, host=host, port=port, log_level="debug" if verbose else "info")


@app.command()
def sync(
    config: Path = typer.Option(
        Path(os.environ.get("CALWRANGLER_CONFIG", "./config.yaml")),
        "--config",
        "-c",
        help="Path to YAML configuration file.",
    ),
    source: list[str] | None = typer.Option(
        None, "--source", "-s", help="Limit sync to specific source ID(s)."
    ),
    destination: list[str] | None = typer.Option(
        None, "--destination", "-d", help="Limit sync to specific destination ID(s)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Compute diffs without writing to targets or state."
    ),
    no_notify: bool = typer.Option(
        False, "--no-notify", help="Suppress Apprise notifications for this run."
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Execute a one-shot calendar sync (ideal for cron, systemd timers, or CI)."""
    _configure_logging(verbose)
    store = ConfigStore(config)
    cfg = store.load()
    state = StateStore(os.environ.get("CALWRANGLER_DB") or cfg.settings.database_path)
    engine = SyncEngine(state_store=state)

    report = asyncio.run(
        engine.sync_all(
            cfg,
            source_ids=source,
            destination_ids=destination,
            dry_run=dry_run,
            notify=not no_notify,
        )
    )

    table = Table(title=f"CalWrangler Sync ({report.run_id}){' [DRY RUN]' if report.dry_run else ''}")
    table.add_column("Source")
    table.add_column("Dest")
    table.add_column("Kept/Fetched", justify="right")
    table.add_column("+Add", justify="right", style="green")
    table.add_column("~Mod", justify="right", style="yellow")
    table.add_column("-Del", justify="right", style="red")
    table.add_column("Notes")

    for st in report.source_stats:
        notes = []
        if st.volatile_uid_detected:
            notes.append("volatile-UID -> fingerprint")
        if st.error:
            notes.append(f"ERR: {st.error}")
        table.add_row(
            st.source_id,
            st.destination_id,
            f"{st.kept_count}/{st.fetched_count}",
            str(st.added),
            str(st.modified),
            str(st.removed),
            "; ".join(notes) or f"{st.duration_ms}ms",
        )
    console.print(table)
    for w in report.notification_warnings:
        console.print(f"[yellow]Notification warning:[/yellow] {w}")
    for err in report.errors:
        if err.startswith("[notifications]"):
            console.print(f"[red]{err}[/red]")
    if report.errors:
        raise typer.Exit(code=1)


@app.command()
def preview(
    target: str = typer.Argument(..., help="Feed URL (ICS/webcal/Google embed) or configured source ID."),
    config: Path | None = typer.Option(None, "--config", "-c"),
    source_type: str = typer.Option("ics", "--type", "-t", help="ics | google_embed | json"),
    timezone: str = typer.Option("America/New_York", "--timezone", "--tz"),
    prefix: str = typer.Option("", "--prefix"),
    exclude: list[str] | None = typer.Option(None, "--exclude", "-x"),
    limit: int = typer.Option(25, "--limit", "-n"),
) -> None:
    """Preview how CalWrangler parses, filters, and transforms a live feed without writing anything."""
    state = StateStore(":memory:")
    engine = SyncEngine(state_store=state)

    if config and config.exists() and "://" not in target:
        cfg = ConfigStore(config).load()
        src = cfg.get_source(target)
        tz = cfg.effective_source_timezone(src)
    else:
        effective_type = "google_embed" if is_google_embed_url(target) else source_type
        src = SourceConfig(
            id="preview",
            name="CLI Preview",
            destination="preview",
            type=effective_type,  # type: ignore[arg-type]
            url=target,
            timezone=timezone,
            filters=FilterConfig(exclude=[FilterRule(pattern=p) for p in (exclude or [])]),
            transforms=TransformConfig(prefix=prefix),
            dedupe=DedupeConfig(uid_strategy="auto"),
        )
        tz = timezone

    res = asyncio.run(engine.preview_source(src, tz))
    console.print(
        f"[bold]Fetched:[/bold] {res['fetched_count']}  "
        f"[bold green]Kept:[/bold green] {res['kept_count']}  "
        f"[bold yellow]Filtered:[/bold yellow] {res['filtered_count']}  "
        f"[bold]Volatile UID:[/bold] {res['volatile_uid_detected']}  "
        f"({res['duration_ms']}ms)"
    )
    for w in res["warnings"]:
        console.print(f"[yellow]Warning:[/yellow] {w}")

    table = Table(show_lines=False)
    table.add_column("Status")
    table.add_column("Start")
    table.add_column("Title")
    table.add_column("Stable Key")
    for item in res["items"][:limit]:
        style = "green" if item.status == "kept" else "dim"
        title = item.transformed_summary
        if item.filter_reason:
            title += f" ({item.filter_reason})"
        table.add_row(item.status, item.start_iso[:16], title, item.stable_key or "-", style=style)
    console.print(table)


@app.command()
def discover(
    url: str = typer.Argument(..., help="Webpage URL or Google Calendar embed URL to inspect."),
) -> None:
    """Discover embedded Google Calendars and .ics/webcal links on a webpage."""
    if is_google_embed_url(url):
        info = extract_google_embed_info(url)
        for cid in info.calendar_ids:
            console.print(f"[green]google_embed[/green] {cid} (tz={info.timezone})")
            console.print(f"  https://calendar.google.com/calendar/ical/{cid}/public/basic.ics")
        return

    resp = httpx.get(url, follow_redirects=True, timeout=20, headers={"User-Agent": "CalWrangler/0.1"})
    resp.raise_for_status()
    feeds = discover_feeds_from_html(resp.text, str(resp.url))
    if not feeds:
        console.print("[yellow]No Google Calendar iframes or ICS links found.[/yellow]")
        raise typer.Exit(code=1)
    for f in feeds:
        console.print(f"[green]{f.kind}[/green] {f.label}\n  {f.url}")


@app.command()
def verify(
    config: Path = typer.Option(
        Path(os.environ.get("CALWRANGLER_CONFIG", "./config.yaml")),
        "--config",
        "-c",
        help="Path to YAML configuration file.",
    ),
    destination: list[str] | None = typer.Option(
        None, "--destination", "-d", help="Filter by destination ID or label."
    ),
    source: list[str] | None = typer.Option(
        None, "--source", "-s", help="Filter by source ID."
    ),
    only_diffs: bool = typer.Option(
        False, "--only-diffs", help="Show only events with transform or sync differences."
    ),
    include_filtered: bool = typer.Option(
        False, "--include-filtered", help="Include events excluded by filter rules."
    ),
    limit: int = typer.Option(100, "--limit", "-n", help="Max event rows to print."),
) -> None:
    """Verify all Source -> Destination events with color-coded inline diffs (no color when identical)."""

    def _render_fc(fc: FieldComparison | None, empty: str = "-") -> Text:
        if fc is None or (not fc.changed and not fc.dest_value):
            return Text(empty)
        if not fc.changed:
            # Explicitly uncolored when identical
            return Text(fc.dest_value)
        txt = Text()
        for seg in fc.segments:
            if seg.op == "delete":
                txt.append(seg.text, style="red strike")
            elif seg.op == "insert":
                txt.append(seg.text, style="green bold")
            else:
                txt.append(seg.text)
        return txt

    cfg = ConfigStore(config).load()
    state = StateStore(os.environ.get("CALWRANGLER_DB") or cfg.settings.database_path)
    report = asyncio.run(
        run_verify(cfg, state, destination_ids=destination, source_ids=source)
    )

    sum_table = Table(title="CalWrangler Verify Summary (Read-Only)")
    sum_table.add_column("Source")
    sum_table.add_column("Destination")
    sum_table.add_column("Kept/Fetched", justify="right")
    sum_table.add_column("Transform Diffs", justify="right")
    sum_table.add_column("Sync Delta")
    sum_table.add_column("Notes")
    for s in report.sources:
        notes = []
        if s.volatile_uid_detected:
            notes.append("volatile-UID")
        if s.error:
            notes.append(f"ERR: {s.error}")
        notes.extend(s.warnings)
        sum_table.add_row(
            s.source_id,
            f"{s.destination_label} ({s.destination_id})",
            f"{s.kept}/{s.fetched}",
            str(s.with_transform_diffs),
            f"+{s.sync_new} ~{s.sync_modified} -{s.sync_removed} (={s.sync_identical})",
            "; ".join(notes) or f"{s.duration_ms}ms",
        )
    console.print(sum_table)

    rows = report.rows
    if not include_filtered:
        rows = [r for r in rows if r.status != "filtered"]
    if only_diffs:
        rows = [r for r in rows if r.has_transform_diffs or r.sync_status != "identical"]

    ev_table = Table(title=f"Source -> Destination Events ({len(rows)} matching; showing up to {limit})")
    ev_table.add_column("Dest / Source")
    ev_table.add_column("Sync")
    ev_table.add_column("Title (Source -> Dest)")
    ev_table.add_column("Time")
    ev_table.add_column("Location")
    ev_table.add_column("Reminders")

    for r in rows[:limit]:
        if r.sync_status == "identical":
            sync_cell = Text("identical")
        elif r.sync_status == "new":
            sync_cell = Text("+new", style="green")
        elif r.sync_status == "modified":
            sync_cell = Text("~mod", style="yellow")
        elif r.sync_status == "removed":
            sync_cell = Text("-del", style="red")
        else:
            sync_cell = Text("filtered", style="dim")

        title_cell = _render_fc(r.summary)
        if r.filter_reason:
            title_cell.append(f"  [{r.filter_reason}]", style="yellow")
        if r.description and r.description.changed:
            title_cell.append("\nNotes: ")
            title_cell.append_text(_render_fc(r.description))

        ev_table.add_row(
            f"{r.destination_label}\n{r.source_id}",
            sync_cell,
            title_cell,
            _render_fc(r.time_field, r.start_iso),
            _render_fc(r.location),
            _render_fc(r.reminders),
        )
    console.print(ev_table)


@app.command("inspect-ics")
def inspect_ics(
    destination: str = typer.Argument(..., help="Destination ID or label to inspect."),
    config: Path = typer.Option(
        Path(os.environ.get("CALWRANGLER_CONFIG", "./config.yaml")),
        "--config",
        "-c",
    ),
    live: bool = typer.Option(
        False, "--live", help="Fetch sources live (dry-run) instead of reading synced SQLite state."
    ),
    raw: bool = typer.Option(False, "--raw", help="Print the raw .ics text to stdout."),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Write the generated .ics file to disk."
    ),
    limit: int = typer.Option(50, "--limit", "-n", help="Max parsed VEVENTs to display."),
) -> None:
    """Inspect a destination's generated .ics file (parsed VEVENT table, RFC-5545 check, or raw output)."""
    cfg = ConfigStore(config).load()
    state = StateStore(os.environ.get("CALWRANGLER_DB") or cfg.settings.database_path)
    data = asyncio.run(inspect_destination_ics(cfg, state, destination, live=live))

    if output is not None:
        output.write_text(data["ics_text"], encoding="utf-8")
        console.print(f"[green]Wrote {data['size_bytes']} bytes to {output}[/green]")

    if raw:
        typer.echo(data["ics_text"])
        return

    rfc_badge = "[green]RFC-5545 VALID[/green]" if data["valid_rfc5545"] else f"[red]INVALID: {data['parse_error']}[/red]"
    console.print(
        f"[bold]{data['destination_name']}[/bold] ({data['mode']}) — "
        f"{data['event_count']} VEVENT(s), {data['size_bytes']} bytes, {rfc_badge}"
    )
    if data["date_min"]:
        console.print(f"Date span: {data['date_min']} -> {data['date_max']}")
    for w in data["warnings"]:
        console.print(f"[yellow]Warning:[/yellow] {w}")

    table = Table(show_lines=False)
    table.add_column("Start")
    table.add_column("End")
    table.add_column("Summary")
    table.add_column("Location")
    table.add_column("Reminders")
    table.add_column("Source")
    for ev in data["events"][:limit]:
        rems = ", ".join(f"{r['method']} {r['minutes']}m" for r in ev["reminders"]) or "-"
        table.add_row(
            ev["start"][:16].replace("T", " "),
            ev["end"][:16].replace("T", " "),
            ev["summary"],
            ev["location"] or "-",
            rems,
            ev["source_id"] or "-",
        )
    console.print(table)


@app.command()
def validate(
    config: Path = typer.Option(
        Path(os.environ.get("CALWRANGLER_CONFIG", "./config.yaml")),
        "--config",
        "-c",
    ),
) -> None:
    """Validate a CalWrangler YAML configuration file."""
    store = ConfigStore(config)
    try:
        cfg = store.load()
    except Exception as exc:
        console.print(f"[bold red]Invalid config:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[bold green]Valid![/bold green] {len(cfg.destinations)} destination(s), "
        f"{len(cfg.sources)} source(s), sync every {cfg.settings.sync_interval_minutes}m."
    )


@app.command()
def init(
    output: Path = typer.Option(Path("./config.yaml"), "--output", "-o"),
    force: bool = typer.Option(False, "--force"),
) -> None:
    """Write a starter config.yaml file in the current directory."""
    if output.exists() and not force:
        console.print(f"[red]{output} already exists.[/red] Pass --force to overwrite.")
        raise typer.Exit(code=1)
    example = Path(__file__).resolve().parents[2] / "config.example.yaml"
    if example.exists():
        shutil.copy2(example, output)
    else:
        output.write_text(
            "version: 1\nsettings:\n  default_timezone: America/New_York\n  sync_interval_minutes: 30\n"
            "destinations:\n  - id: town\n    name: Town & Community\n    type: ics_only\n    publish_ics: true\n"
            "sources: []\n",
            encoding="utf-8",
        )
    console.print(f"[green]Wrote starter configuration to {output}[/green]")


@notify_app.command("test")
def notify_test(
    config: Path = typer.Option(
        Path(os.environ.get("CALWRANGLER_CONFIG", "./config.yaml")),
        "--config",
        "-c",
        help="Path to YAML configuration file.",
    ),
    url: list[str] | None = typer.Option(
        None,
        "--url",
        "-u",
        help="Optional Apprise URL(s) to test instead of notifications.urls from config.yaml.",
    ),
    message: str | None = typer.Option(
        None,
        "--message",
        "-m",
        help="Optional custom message body for the test notification.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Send a test notification via Apprise and report per-target delivery results."""
    _configure_logging(verbose)
    if config.exists():
        cfg = ConfigStore(config).load()
    elif url:
        cfg = AppConfig()
    else:
        console.print(
            f"[bold red]Config file not found:[/bold red] {config} "
            "(pass --url to test an ad-hoc Apprise URL)"
        )
        raise typer.Exit(code=1)

    res = send_test_notification(cfg, urls=url or None, message=message)

    if not res.results:
        for err in res.errors:
            console.print(f"[bold red]{err}[/bold red]")
        raise typer.Exit(code=1)

    table = Table(title="CalWrangler Notification Test")
    table.add_column("Target (Redacted)")
    table.add_column("Status")
    table.add_column("Details")

    for item in res.results:
        if item.ok and item.used_v1_fallback:
            status = Text("OK (v1 fallback)", style="yellow bold")
        elif item.ok:
            status = Text("OK", style="green bold")
        else:
            status = Text("FAILED", style="red bold")
        detail = item.warning or item.detail
        table.add_row(item.url_redacted, status, detail)

    console.print(table)
    if not res.ok:
        raise typer.Exit(code=1)
