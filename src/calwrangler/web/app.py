"""FastAPI Web UI, REST API, OAuth 2.0 flow, cleaned .ics feed server, and background scheduler."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from google_auth_oauthlib.flow import Flow
from pydantic import BaseModel

from calwrangler import __version__
from calwrangler.config import (
    AppConfig,
    ConfigStore,
    DedupeConfig,
    FilterConfig,
    FilterRule,
    SourceConfig,
    TextReplaceRule,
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
from calwrangler.targets.google_calendar import GOOGLE_CALENDAR_SCOPES
from calwrangler.targets.ics_export import build_destination_ics
from calwrangler.verify import inspect_destination_ics, run_verify

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


class SyncTriggerRequest(BaseModel):
    source_ids: list[str] | None = None
    destination_ids: list[str] | None = None
    dry_run: bool = False
    notify: bool = True


class PreviewRequest(BaseModel):
    source_id: str | None = None
    url: str | None = None
    type: str = "ics"
    timezone: str | None = None
    prefix: str = ""
    suffix: str = ""
    append_notes: str = ""
    exclude_patterns: list[str] = []
    include_patterns: list[str] = []
    replace_pattern: str = ""
    replace_with: str = ""
    replace_regex: bool = False
    past_days: int | None = 30
    future_days: int | None = 365
    uid_strategy: str = "auto"


class ConfigUpdateRequest(BaseModel):
    yaml_text: str


class DiscoverRequest(BaseModel):
    url: str


class VerifyRequest(BaseModel):
    destination_ids: list[str] | None = None
    source_ids: list[str] | None = None
    include_disabled: bool = False


class NotifyTestRequest(BaseModel):
    urls: list[str] | None = None
    message: str | None = None


def create_app(
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    *,
    enable_scheduler: bool = True,
    read_only_config: bool | None = None,
    engine: SyncEngine | None = None,
) -> FastAPI:
    """Create and wire the FastAPI application + APScheduler lifecycle."""
    cfg_path = Path(config_path or os.environ.get("CALWRANGLER_CONFIG", "./config.yaml"))
    config_store = ConfigStore(cfg_path, read_only_override=read_only_config)

    try:
        initial_cfg = config_store.load()
    except Exception:
        initial_cfg = AppConfig()

    resolved_db = Path(
        db_path
        or os.environ.get("CALWRANGLER_DB")
        or initial_cfg.settings.database_path
    )
    state_store = StateStore(resolved_db)
    sync_engine = engine or SyncEngine(state_store=state_store)
    sync_lock = asyncio.Lock()
    scheduler: AsyncIOScheduler | None = None
    oauth_states: dict[str, str] = {}

    async def _run_sync(
        *,
        source_ids: list[str] | None = None,
        destination_ids: list[str] | None = None,
        dry_run: bool | None = None,
        notify: bool = True,
    ) -> dict[str, Any]:
        if sync_lock.locked():
            raise HTTPException(status_code=409, detail="A sync run is already in progress")
        async with sync_lock:
            cfg = config_store.load()
            report = await sync_engine.sync_all(
                cfg,
                source_ids=source_ids,
                destination_ids=destination_ids,
                dry_run=dry_run,
                notify=notify,
            )
            return {
                "run_id": report.run_id,
                "status": report.status,
                "dry_run": report.dry_run,
                "added": report.total_added,
                "modified": report.total_modified,
                "removed": report.total_removed,
                "errors": report.errors,
                "notification_attempted": report.notification_attempted,
                "notification_ok": report.notification_ok,
                "notification_warnings": report.notification_warnings,
                "sources": [asdict(s) for s in report.source_stats],
                "changes": [c.to_dict() for c in report.changes],
            }

    async def _scheduled_job() -> None:
        if sync_lock.locked():
            logger.info("Skipping scheduled sync because a sync is already running")
            return
        try:
            await _run_sync()
        except Exception as exc:
            logger.exception("Scheduled sync failed: %s", exc)

    def _reschedule(minutes: int) -> None:
        if scheduler is None:
            return
        scheduler.add_job(
            _scheduled_job,
            trigger="interval",
            minutes=max(1, minutes),
            id="calwrangler_periodic_sync",
            replace_existing=True,
            max_instances=1,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal scheduler
        if enable_scheduler:
            scheduler = AsyncIOScheduler()
            scheduler.start()
            try:
                cfg = config_store.load()
                _reschedule(cfg.settings.sync_interval_minutes)
            except Exception as exc:
                logger.warning("Scheduler initialized without active config: %s", exc)
        yield
        if scheduler is not None:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="CalWrangler", version=__version__, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    # Expose handles for programmatic/test access
    app.state.config_store = config_store
    app.state.state_store = state_store
    app.state.engine = sync_engine

    # ------------------------------------------------------------------
    # Health & Cleaned ICS Feeds
    # ------------------------------------------------------------------
    @app.get("/health")
    async def health() -> dict[str, Any]:
        try:
            cfg = config_store.load()
            cfg_ok = True
            cfg_err = None
        except Exception as exc:
            cfg = AppConfig()
            cfg_ok = False
            cfg_err = str(exc)
        recent = state_store.get_recent_runs(limit=1)
        return {
            "status": "ok" if cfg_ok else "degraded",
            "version": __version__,
            "config_valid": cfg_ok,
            "config_error": cfg_err,
            "destinations": len(cfg.destinations),
            "sources": len(cfg.sources),
            "sync_in_progress": sync_lock.locked(),
            "last_run": recent[0] if recent else None,
        }

    @app.get("/feeds/{destination_id}.ics")
    async def get_destination_ics_feed(
        destination_id: str,
        token: str | None = Query(default=None),
    ) -> Response:
        cfg = config_store.load()
        try:
            dest = cfg.get_destination(destination_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Unknown destination: {destination_id}") from exc

        if not dest.publish_ics:
            raise HTTPException(status_code=403, detail="ICS export is disabled for this destination")
        if dest.ics_feed_token and token != dest.ics_feed_token:
            raise HTTPException(status_code=401, detail="Invalid or missing feed token")

        records = state_store.get_destination_events(dest.id)
        tz = dest.timezone or cfg.settings.default_timezone
        ics_bytes = build_destination_ics(dest.name, records, default_timezone=tz)
        return Response(
            content=ics_bytes,
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'inline; filename="{dest.id}.ics"'},
        )

    # ------------------------------------------------------------------
    # HTML Web UI Routes
    # ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        config_error = None
        try:
            cfg = config_store.load()
        except Exception as exc:
            cfg = AppConfig()
            config_error = str(exc)

        source_statuses = state_store.get_all_source_statuses()
        dest_counts = state_store.count_destination_events()
        recent_runs = state_store.get_recent_runs(limit=8)
        recent_changes = state_store.get_recent_changes(limit=25)
        oauth_connected = state_store.get_oauth_token("google_default") is not None
        active_notify_urls = [
            u.strip()
            for u in cfg.notifications.urls
            if u and u.strip() and not u.strip().startswith("${")
        ]

        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "active_page": "dashboard",
                "version": __version__,
                "config": cfg,
                "config_error": config_error,
                "read_only": config_store.is_read_only,
                "source_statuses": source_statuses,
                "dest_counts": dest_counts,
                "recent_runs": recent_runs,
                "recent_changes": recent_changes,
                "oauth_connected": oauth_connected,
                "sync_in_progress": sync_lock.locked(),
                "notify_target_count": len(active_notify_urls),
            },
        )

    @app.get("/preview", response_class=HTMLResponse)
    async def preview_page(request: Request, source_id: str | None = None) -> HTMLResponse:
        try:
            cfg = config_store.load()
        except Exception:
            cfg = AppConfig()
        selected_source = None
        if source_id:
            try:
                selected_source = cfg.get_source(source_id)
            except KeyError:
                selected_source = None
        return templates.TemplateResponse(
            request=request,
            name="preview.html",
            context={
                "active_page": "preview",
                "version": __version__,
                "config": cfg,
                "selected_source": selected_source,
            },
        )

    @app.get("/config", response_class=HTMLResponse)
    async def config_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="config_editor.html",
            context={
                "active_page": "config",
                "version": __version__,
                "config_path": str(config_store.path),
                "read_only": config_store.is_read_only,
                "raw_yaml": config_store.load_raw_text(),
            },
        )

    @app.get("/history", response_class=HTMLResponse)
    async def history_page(request: Request) -> HTMLResponse:
        runs = state_store.get_recent_runs(limit=40)
        for r in runs:
            r["changes"] = state_store.get_run_changes(r["run_id"])
        return templates.TemplateResponse(
            request=request,
            name="history.html",
            context={
                "active_page": "history",
                "version": __version__,
                "runs": runs,
            },
        )

    @app.get("/verify", response_class=HTMLResponse)
    async def verify_page(
        request: Request,
        destination_id: str | None = None,
        source_id: str | None = None,
    ) -> HTMLResponse:
        try:
            cfg = config_store.load()
        except Exception:
            cfg = AppConfig()
        return templates.TemplateResponse(
            request=request,
            name="verify.html",
            context={
                "active_page": "verify",
                "version": __version__,
                "config": cfg,
                "selected_destination": destination_id,
                "selected_source": source_id,
            },
        )

    @app.get("/ics", response_class=HTMLResponse)
    async def ics_inspector_page(
        request: Request,
        destination_id: str | None = None,
    ) -> HTMLResponse:
        try:
            cfg = config_store.load()
        except Exception:
            cfg = AppConfig()
        return templates.TemplateResponse(
            request=request,
            name="ics_inspector.html",
            context={
                "active_page": "ics",
                "version": __version__,
                "config": cfg,
                "selected_destination": destination_id,
            },
        )

    # ------------------------------------------------------------------
    # REST API Routes
    # ------------------------------------------------------------------
    @app.post("/api/sync")
    async def api_sync(payload: SyncTriggerRequest) -> JSONResponse:
        result = await _run_sync(
            source_ids=payload.source_ids,
            destination_ids=payload.destination_ids,
            dry_run=payload.dry_run,
            notify=payload.notify,
        )
        return JSONResponse(result)

    @app.post("/api/notifications/test")
    async def api_test_notifications(payload: NotifyTestRequest | None = None) -> JSONResponse:
        req = payload or NotifyTestRequest()
        try:
            cfg = config_store.load()
        except Exception as exc:
            if not req.urls:
                raise HTTPException(status_code=400, detail=f"Failed to load config: {exc}") from exc
            cfg = AppConfig()
        delivery = await asyncio.to_thread(
            send_test_notification,
            cfg,
            urls=req.urls,
            message=req.message,
        )
        return JSONResponse(delivery.to_dict(), status_code=200 if delivery.ok else 400)

    @app.post("/api/preview")
    async def api_preview(payload: PreviewRequest) -> JSONResponse:
        try:
            cfg = config_store.load()
        except Exception:
            cfg = AppConfig()

        if payload.source_id and not payload.url:
            try:
                src = cfg.get_source(payload.source_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"Unknown source: {payload.source_id}") from exc
            tz = cfg.effective_source_timezone(src)
        else:
            if not payload.url:
                raise HTTPException(status_code=400, detail="Provide either source_id or url")
            replace_rules = []
            if payload.replace_pattern:
                replace_rules.append(
                    TextReplaceRule(
                        pattern=payload.replace_pattern,
                        replacement=payload.replace_with,
                        regex=payload.replace_regex,
                    )
                )
            src_type = payload.type
            if src_type == "ics" and is_google_embed_url(payload.url):
                src_type = "google_embed"

            src = SourceConfig(
                id=payload.source_id or "preview",
                name="Ad-hoc Preview",
                destination="preview",
                type=src_type,  # type: ignore[arg-type]
                url=payload.url,
                timezone=payload.timezone or cfg.settings.default_timezone,
                filters=FilterConfig(
                    include=[FilterRule(pattern=p) for p in payload.include_patterns if p.strip()],
                    exclude=[FilterRule(pattern=p) for p in payload.exclude_patterns if p.strip()],
                    past_days=payload.past_days,
                    future_days=payload.future_days,
                ),
                transforms=TransformConfig(
                    prefix=payload.prefix,
                    suffix=payload.suffix,
                    append_notes=payload.append_notes,
                    replace=replace_rules,
                ),
                dedupe=DedupeConfig(uid_strategy=payload.uid_strategy),  # type: ignore[arg-type]
            )
            tz = src.timezone or cfg.settings.default_timezone

        try:
            res = await sync_engine.preview_source(src, tz, config=cfg if payload.source_id else None)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        res["items"] = [asdict(i) for i in res["items"]]
        return JSONResponse(res)

    @app.post("/api/verify")
    async def api_verify(payload: VerifyRequest) -> JSONResponse:
        cfg = config_store.load()
        report = await run_verify(
            cfg,
            state_store,
            destination_ids=payload.destination_ids,
            source_ids=payload.source_ids,
            include_disabled=payload.include_disabled,
            http_client=sync_engine._http_client,
        )
        return JSONResponse(report.to_dict())

    @app.get("/api/ics/{destination_id}")
    async def api_inspect_ics(
        destination_id: str,
        live: bool = Query(default=False),
    ) -> JSONResponse:
        cfg = config_store.load()
        try:
            data = await inspect_destination_ics(
                cfg,
                state_store,
                destination_id,
                live=live,
                http_client=sync_engine._http_client,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(data)

    @app.post("/api/discover")
    async def api_discover(payload: DiscoverRequest) -> JSONResponse:
        url = payload.url.strip()
        if is_google_embed_url(url):
            info = extract_google_embed_info(url)
            return JSONResponse(
                {
                    "feeds": [
                        {
                            "url": f"https://calendar.google.com/calendar/ical/{cid}/public/basic.ics",
                            "kind": "google_embed",
                            "label": cid,
                            "timezone": info.timezone,
                            "calendar_id": cid,
                        }
                        for cid in info.calendar_ids
                    ]
                }
            )
        try:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.get(
                    url,
                    headers={"User-Agent": "CalWrangler/0.1"},
                    timeout=20,
                )
                resp.raise_for_status()
                feeds = discover_feeds_from_html(resp.text, str(resp.url))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"feeds": [asdict(f) for f in feeds]})

    @app.post("/api/config/validate")
    async def api_validate_config(payload: ConfigUpdateRequest) -> JSONResponse:
        try:
            cfg = config_store.validate_yaml_text(payload.yaml_text)
        except Exception as exc:
            return JSONResponse({"valid": False, "error": str(exc)}, status_code=400)
        return JSONResponse(
            {
                "valid": True,
                "destinations": len(cfg.destinations),
                "sources": len(cfg.sources),
            }
        )

    @app.post("/api/config")
    async def api_save_config(payload: ConfigUpdateRequest) -> JSONResponse:
        if config_store.is_read_only:
            raise HTTPException(status_code=403, detail="Configuration is read-only")
        try:
            cfg = config_store.save_raw_text(payload.yaml_text)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _reschedule(cfg.settings.sync_interval_minutes)
        return JSONResponse(
            {
                "saved": True,
                "destinations": len(cfg.destinations),
                "sources": len(cfg.sources),
                "sync_interval_minutes": cfg.settings.sync_interval_minutes,
            }
        )

    # ------------------------------------------------------------------
    # Google OAuth 2.0 Web Flow (optional alternative to Service Account)
    # ------------------------------------------------------------------
    def _build_oauth_flow(cfg: AppConfig) -> Flow:
        ga = cfg.settings.google_auth
        if not ga.oauth_client_id or not ga.oauth_client_secret:
            raise HTTPException(
                status_code=400,
                detail="Configure google_auth.oauth_client_id and oauth_client_secret first",
            )
        client_config = {
            "web": {
                "client_id": ga.oauth_client_id,
                "client_secret": ga.oauth_client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [ga.oauth_redirect_uri],
            }
        }
        return Flow.from_client_config(
            client_config,
            scopes=GOOGLE_CALENDAR_SCOPES,
            redirect_uri=ga.oauth_redirect_uri,
        )

    @app.get("/auth/google/start")
    async def google_oauth_start() -> RedirectResponse:
        cfg = config_store.load()
        flow = _build_oauth_flow(cfg)
        auth_url, state = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
        )
        oauth_states[state] = "google_default"
        return RedirectResponse(url=auth_url)

    @app.get("/auth/google/callback")
    async def google_oauth_callback(
        state: str = Query(...),
        code: str = Query(...),
    ) -> RedirectResponse:
        account_key = oauth_states.pop(state, None)
        if not account_key:
            raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
        cfg = config_store.load()
        flow = _build_oauth_flow(cfg)
        flow.fetch_token(code=code)
        creds = flow.credentials
        state_store.save_oauth_token(
            account_key,
            {
                "token": creds.token,
                "refresh_token": creds.refresh_token,
                "token_uri": creds.token_uri,
                "client_id": creds.client_id,
                "client_secret": creds.client_secret,
                "scopes": list(creds.scopes or GOOGLE_CALENDAR_SCOPES),
            },
        )
        return RedirectResponse(url="/?oauth=connected")

    return app
