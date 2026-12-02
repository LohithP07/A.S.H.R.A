"""FastAPI application for A.S.H.R.A.

The API keeps the original viewer contract and adds the Phase 1 foundation:

    GET  /health          liveness + version
    GET  /status          configuration, vault, session, and tool summary
    POST /chat            complete answer (existing contract)
    POST /chat/stream     server-sent events for the same answer
    POST /remember        create a capture
    POST /append          append to a capture
    POST /rename          rename a capture
    POST /forget          delete a capture (confirmation required)
    GET  /sessions/{id}   persisted conversation history
    GET  /tools           tools the caller may use
    POST /tools/invoke    invoke a tool through the permission gate
    GET  /agents          specialist subagents and their scopes
    GET  /integrations    connected MCP servers and their tools
    GET  /approvals       pending and recent approval requests
    POST /approvals/{id}  approve or deny a pending tool call
    GET  /audit           recent audit events
    POST /rebuild         rebuild the viewer graph

Every request gets an ``X-Request-ID``.  Chat, vault, and tool actions are
written to the SQLite audit log.  API keys are never returned by any endpoint.
"""

from __future__ import annotations

import json
import logging
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import build
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware

from . import __version__
from .agents import (
    SPAWN_TOOL_NAME,
    AgentRegistry,
    SubagentRunner,
    build_default_agents,
    build_spawn_tool,
    tool_context,
)
from .chat import ChatService
from .config import CHAT_MODELS, load_config
from .connectors import ConnectorRegistry
from .control import read_pause, set_pause
from .credentials import CredentialVault, get_vault
from .db import Database, SCHEMA_VERSION, SQLiteSessionStore
from .errors import (
    ApprovalRequired,
    CapabilityDenied,
    ConfigError,
    ConnectorError,
    ConnectorNotFound,
    CredentialError,
    NotConfiguredError,
    PermissionDenied,
    ProviderError,
    RateLimited,
    ToolInputError,
    ToolNotFound,
)
from .integrations import IntegrationManager, load_integrations
from .mail import MailService
from .memory import MemoryStore
from .models import catalog, find, selected, write_selection
from .notes import load_notes
from .ollama import local_health
from .orchestrator import Orchestrator
from .remember import append as append_capture
from .remember import forget as forget_capture
from .remember import remember as remember_capture
from .remember import rename as rename_capture
from .router import LANE_CLOUD, LANE_LOCAL
from .sessions import SESSION_RE
from .tools import Permission, ToolRegistry, build_default_registry, parse_permission

VERSION = __version__
MAX_BODY_BYTES = 64 * 1024
BLOCKED_NAMES = {"config.json", ".env", ".git"}

# Loopback-only service: reject every other Host header.  "testserver" is the
# Starlette TestClient default; it is a single-label name that cannot be
# registered as a public domain, so it adds no rebinding surface.
ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "testserver"})
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
TRUSTED_FETCH_SITES = frozenset({"same-origin", "none"})

logger = logging.getLogger("ashra.api")


# ---------------------------------------------------------------------------
# request models
# ---------------------------------------------------------------------------
class ChatRequest(BaseModel):
    question: str = ""
    session_id: str | None = None
    permission: str = "read"


class RememberRequest(BaseModel):
    text: str = ""
    source: str = "typed"


class CaptureTarget(BaseModel):
    path: str | None = None
    last: bool = False


class AppendRequest(CaptureTarget):
    text: str = ""


class RenameRequest(CaptureTarget):
    title: str = ""


class ForgetRequest(CaptureTarget):
    confirm: bool = False


class ToolInvokeRequest(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    permission: str = "read"


class ApprovalDecision(BaseModel):
    approve: bool = False


class AutonomyCommand(BaseModel):
    reason: str = ""


class MailSyncRequest(BaseModel):
    force: bool = False


class ModelSelectRequest(BaseModel):
    model: str = ""


class MemoryCreate(BaseModel):
    content: str = ""
    kind: str = "fact"
    status: str = "proposed"
    source: str = "manual"
    source_ref: str | None = None
    confidence: float | None = None
    sensitivity: str | None = None
    entities: list[str] = Field(default_factory=list)
    pinned: bool = False


class MemoryPropose(BaseModel):
    text: str = ""
    source: str = "manual"
    source_ref: str | None = None


class MemoryRemember(BaseModel):
    text: str = ""
    source: str = "manual"
    source_ref: str | None = None


class MemoryUpdate(BaseModel):
    content: str | None = None
    kind: str | None = None
    pinned: bool | None = None
    confidence: float | None = None
    sensitivity: str | None = None
    entities: list[str] | None = None


class MemoryForget(BaseModel):
    confirm: bool = False


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _error(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status)


def _hostname(value: str | None) -> str:
    """Return the lower-case hostname from a Host header or URL authority."""
    if not value:
        return ""
    try:
        return (urlsplit(f"//{value.strip()}").hostname or "").lower()
    except ValueError:
        return ""


def _origin_allowed(origin: str) -> bool:
    """Allow only http(s) origins on this machine (or the test client)."""
    try:
        parsed = urlsplit(origin.strip())
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and _hostname(parsed.netloc) in ALLOWED_HOSTS
    )


def _sse(event: dict[str, Any]) -> str:
    name = str(event.get("event", "message"))
    return f"event: {name}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


class BodyLimitMiddleware:
    """Enforce the request-body cap while streaming, including chunked bodies."""

    def __init__(self, app: Any, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max(1, int(max_bytes))

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        if (
            scope.get("method") in {"GET", "HEAD", "OPTIONS"}
            and "transfer-encoding" not in headers
        ):
            await self.app(scope, receive, send)
            return

        transfer_encoding = headers.get("transfer-encoding", "").lower()
        content_length = headers.get("content-length")
        if content_length is not None and "chunked" not in transfer_encoding:
            try:
                length = int(content_length)
            except ValueError:
                length = 0
            if length <= self.max_bytes:
                await self.app(scope, receive, send)
                return
            response = JSONResponse(
                {"error": "payload_too_large", "detail": "Payload is too large."},
                status_code=413,
            )
            await response(scope, receive, send)
            return

        # No Content-Length: a chunked or streamed body.  Buffer only up to the
        # cap, then replay it to the application as one request message.
        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            if message.get("type") != "http.request":
                continue
            body.extend(message.get("body", b""))
            if len(body) > self.max_bytes:
                response = JSONResponse(
                    {
                        "error": "payload_too_large",
                        "detail": "Payload is too large.",
                    },
                    status_code=413,
                )
                await response(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay, send)


def _error_code(exc: Exception) -> str:
    if isinstance(exc, NotConfiguredError):
        return "model_not_configured"
    if isinstance(exc, ConfigError):
        return "config_error"
    if isinstance(exc, ProviderError):
        return "provider_error"
    if isinstance(exc, ToolNotFound):
        return "tool_not_found"
    if isinstance(exc, PermissionDenied):
        return "permission_denied"
    if isinstance(exc, ApprovalRequired):
        return "approval_required"
    if isinstance(exc, (ToolInputError, ValueError)):
        return "bad_request"
    return "server_error"


def _capture_payload(
    result: Any,
    memories: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "ok": True,
        "title": result.title,
        "path": result.path,
        "node": result.node,
        "related": result.related,
        "reply": result.reply,
        "created": result.created,
        "source": result.source,
        "memories": memories or [],
        "graph": result.graph,
    }


def _tool_audit(database: Database):
    def record(payload: dict[str, Any]) -> None:
        database.record_audit(
            "tool",
            str(payload.get("tool", "unknown")),
            status=str(payload.get("status", "ok")),
            permission=payload.get("permission"),
            request_id=payload.get("request_id"),
            detail=payload,
        )

    return record


def _agent_audit(database: Database):
    def record(payload: dict[str, Any]) -> None:
        database.record_audit(
            "agent",
            str(payload.get("agent", "unknown")),
            status=str(payload.get("status", "ok")),
            permission=payload.get("permission"),
            request_id=payload.get("request_id"),
            detail=payload,
        )

    return record


def _model_audit(database: Database):
    """Record every lane decision (FR-P6).

    The lane and the payload's sensitivity class are the point: a cloud call
    must say why it was allowed and what class it carried.
    """

    def record(payload: dict[str, Any]) -> None:
        database.record_audit(
            "model",
            str(payload.get("lane", "unknown")),
            status=str(payload.get("status", "ok")),
            detail=payload,
        )

    return record


def _request_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


# ---------------------------------------------------------------------------
# app factory
# ---------------------------------------------------------------------------
def create_app(
    base_dir: Path | None = None,
    *,
    chat: ChatService | None = None,
    database: Database | None = None,
    registry: ToolRegistry | None = None,
    orchestrator: Orchestrator | None = None,
    integrations: IntegrationManager | None = None,
    agents: AgentRegistry | None = None,
    memory: MemoryStore | None = None,
    connectors: ConnectorRegistry | None = None,
    vault: CredentialVault | None = None,
    mail: MailService | None = None,
    viewer_dir: Path | None = None,
) -> FastAPI:
    base = Path(base_dir or Path(__file__).resolve().parent.parent)
    viewer = Path(viewer_dir or base / "viewer")
    db = database or Database(base / "data" / "ashra.db")
    sessions = SQLiteSessionStore(db)
    memory_store = memory or MemoryStore(db)
    credential_vault = vault if vault is not None else get_vault()
    service = chat or ChatService(
        base,
        sessions=sessions,
        memory=memory_store,
        audit=_model_audit(db),
        vault=credential_vault,
    )
    tools = registry or build_default_registry(
        base,
        audit=_tool_audit(db),
        memory=memory_store,
    )

    agent_registry = agents or AgentRegistry(build_default_agents())
    subagents: SubagentRunner | None = None
    if isinstance(service, ChatService):

        def subagent_provider():
            # Delegated work inherits private context, so it defaults to the
            # local lane whenever one is declared.
            config = load_config(service.config_path)
            lane = (
                LANE_LOCAL
                if (config.local_model or config.provider in {"ollama", "local"})
                else LANE_CLOUD
            )
            return service.provider_for(config, lane)

        subagents = SubagentRunner(
            tools,
            subagent_provider,
            audit=_agent_audit(db),
        )
        try:
            tools.get(SPAWN_TOOL_NAME)
        except ToolNotFound:
            tools.register(build_spawn_tool(subagents, agent_registry))

    agent = orchestrator
    if agent is None and isinstance(service, ChatService):
        agent = Orchestrator(service, tools, db)

    integration_manager = integrations
    if integration_manager is None:
        configs = load_integrations(base / "config.json")
        if configs:
            integration_manager = IntegrationManager(configs)

    connector_registry = (
        connectors if connectors is not None else ConnectorRegistry(database=db)
    )
    mailbox = mail or MailService(base, db, credential_vault)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        db.initialize()
        if integration_manager is not None:
            # Probing an MCP server can block; keep it off the event loop.
            await run_in_threadpool(integration_manager.connect_all)
            integration_manager.register_tools(tools)
        try:
            yield
        finally:
            if integration_manager is not None:
                integration_manager.close()

    app = FastAPI(
        title="A.S.H.R.A",
        version=VERSION,
        description="Local-first, note-grounded personal assistant.",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.base_dir = base
    app.state.database = db
    app.state.chat = service
    app.state.tools = tools
    app.state.orchestrator = agent
    app.state.integrations = integration_manager
    app.state.agents = agent_registry
    app.state.subagents = subagents
    app.state.memory = memory_store
    app.state.connectors = connector_registry
    app.state.vault = credential_vault
    app.state.mailbox = mailbox

    # Compress large static assets and JSON.  Event streams are excluded by
    # Starlette's default content-type filter, so SSE still flushes per token.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(BodyLimitMiddleware, max_bytes=MAX_BODY_BYTES)

    # ------------------------------------------------------------------
    # middleware
    # ------------------------------------------------------------------
    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        request.state.request_id = request_id

        # DNS rebinding: a page on an attacker domain that resolves to
        # 127.0.0.1 still sends that domain in Host, so only accept our own.
        if _hostname(request.headers.get("host")) not in ALLOWED_HOSTS:
            return _error(400, "invalid_host", "Invalid Host header.")

        # Browsers attach Origin to cross-origin writes and Sec-Fetch-Site to
        # every request.  A loopback caller (CLI, tests) sends neither.
        if request.method in UNSAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None and not _origin_allowed(origin):
                return _error(403, "forbidden_origin", "Cross-origin request rejected.")
            fetch_site = request.headers.get("sec-fetch-site")
            if (
                fetch_site is not None
                and fetch_site.strip().lower() not in TRUSTED_FETCH_SITES
            ):
                return _error(403, "forbidden_origin", "Cross-site request rejected.")

        path = unquote(request.url.path)
        parts = [part for part in path.split("/") if part]
        if any(part.lower() in BLOCKED_NAMES for part in parts):
            return _error(404, "not_found", "Not found.")

        length_header = request.headers.get("content-length")
        if length_header:
            try:
                length = int(length_header)
            except ValueError:
                return _error(400, "bad_request", "Invalid Content-Length header.")
            if length > MAX_BODY_BYTES:
                return _error(413, "payload_too_large", "Payload is too large.")

        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        # Static viewer assets may be cached; API responses may not.  Vendor
        # libraries are pinned by a version query string, so they are safe to
        # keep for a year.  HTML/CSS/JS revalidate, which is a cheap 304.
        if path.startswith("/vendor/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path == "/" or path.endswith((".html", ".css", ".js", ".svg", ".png")):
            response.headers["Cache-Control"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if path != "/api/docs":
            # Swagger UI is a local developer surface that loads its own CDN
            # bundle and inline bootstrap; the product pages use this policy.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src 'self' https://fonts.gstatic.com; "
                "img-src 'self' data:; "
                "connect-src 'self'; "
                "frame-ancestors 'none'; "
                "base-uri 'none'; "
                "form-action 'self'"
            )
        logger.info("%s %s -> %s [%s]", request.method, path, response.status_code, request_id)
        return response

    # ------------------------------------------------------------------
    # exception mapping
    # ------------------------------------------------------------------
    @app.exception_handler(NotConfiguredError)
    async def not_configured(_request: Request, exc: NotConfiguredError):
        return _error(503, "model_not_configured", str(exc))

    @app.exception_handler(ConfigError)
    async def config_error(_request: Request, exc: ConfigError):
        return _error(500, "config_error", str(exc))

    @app.exception_handler(ProviderError)
    async def provider_error(_request: Request, exc: ProviderError):
        return _error(502, "provider_error", str(exc))

    @app.exception_handler(ToolNotFound)
    async def tool_not_found(_request: Request, exc: ToolNotFound):
        return _error(404, "tool_not_found", str(exc))

    @app.exception_handler(PermissionDenied)
    async def permission_denied(_request: Request, exc: PermissionDenied):
        return _error(403, "permission_denied", str(exc))

    @app.exception_handler(ApprovalRequired)
    async def approval_required(_request: Request, exc: ApprovalRequired):
        return _error(409, "approval_required", str(exc))

    @app.exception_handler(ToolInputError)
    async def tool_input_error(_request: Request, exc: ToolInputError):
        return _error(400, "bad_request", str(exc))

    @app.exception_handler(CapabilityDenied)
    async def capability_denied(_request: Request, exc: CapabilityDenied):
        return _error(403, "capability_denied", str(exc))

    @app.exception_handler(ConnectorNotFound)
    async def connector_not_found(_request: Request, exc: ConnectorNotFound):
        return _error(404, "connector_not_found", str(exc))

    @app.exception_handler(RateLimited)
    async def rate_limited(_request: Request, exc: RateLimited):
        return _error(429, "rate_limited", str(exc))

    @app.exception_handler(ConnectorError)
    async def connector_error(_request: Request, exc: ConnectorError):
        return _error(400, "connector_error", str(exc))

    @app.exception_handler(ValueError)
    async def value_error(_request: Request, exc: ValueError):
        return _error(400, "bad_request", str(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _exc: RequestValidationError):
        return _error(400, "bad_request", "Send valid JSON with the expected fields.")

    @app.exception_handler(Exception)
    async def unexpected_error(_request: Request, exc: Exception):
        logger.error("unexpected error: %s\n%s", exc, traceback.format_exc())
        return _error(
            500,
            "server_error",
            "A.S.H.R.A hit an unexpected error. Check the server log.",
        )

    # ------------------------------------------------------------------
    # health / status
    # ------------------------------------------------------------------
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "name": "A.S.H.R.A",
            "version": VERSION,
            "time": time.time(),
        }

    @app.get("/health/local")
    def health_local() -> dict[str, Any]:
        """Is the local lane usable right now, and if not, why?

        A missing server or model is a limitation the owner should see by name:
        the app must never answer a private request by quietly going remote.
        """
        try:
            config = load_config(base / "config.json")
        except ConfigError as exc:
            return {
                "status": "unconfigured",
                "model": "",
                "models": [],
                "detail": str(exc),
            }
        return local_health(config)

    @app.get("/status")
    def status() -> dict[str, Any]:
        config = None
        config_error = None
        try:
            config = load_config(base / "config.json")
        except ConfigError as exc:
            config_error = str(exc)

        notes_dir = base / "notes"
        note_count = 0
        try:
            note_count = sum(1 for _ in notes_dir.rglob("*.md"))
        except OSError:
            pass

        memory_stats = memory_store.stats()
        try:
            mail_status = mailbox.status()
        except ConfigError as exc:
            mail_status = {
                "connector": "gmail",
                "enabled": False,
                "configured": False,
                "error": str(exc),
                "limitations": [str(exc)],
            }
        return {
            "status": "ok",
            "name": "A.S.H.R.A",
            "version": VERSION,
            "configured": bool(config and config.configured),
            "provider": config.provider if config else None,
            "model": config.model if config else None,
            "local_model": config.for_local().model if config else None,
            "local_base": config.for_local().api_base if config else None,
            "cloud_configured": bool(config and config.cloud_configured),
            "chat_model": selected(config) if config else None,
            "models": (
                [option.as_dict() for option in catalog(config, credential_vault)]
                if config
                else []
            ),
            "config_error": config_error,
            "notes": note_count,
            "memories": memory_stats["total"],
            "memory_proposals": memory_stats["proposed"],
            "proposals": db.count_proposals(),
            "sessions": db.count_sessions(),
            "messages": db.count_messages(),
            "approvals": db.count_approvals(),
            "paused": read_pause(base) is not None,
            "tools": len(tools.list(Permission.ADMIN)),
            "agents": len(agent_registry),
            "connectors": len(connector_registry),
            "mail": mail_status,
            "integrations": (
                integration_manager.status() if integration_manager is not None else []
            ),
            "database": str(db.path),
            "viewer": str(viewer),
        }

    # ------------------------------------------------------------------
    # model picker
    # ------------------------------------------------------------------
    @app.get("/models")
    def models() -> Any:
        """The two answer models and which one is selected."""
        try:
            config = load_config(base / "config.json")
        except ConfigError as exc:
            return _error(503, "config_error", str(exc))
        options = catalog(config, credential_vault)
        return {
            "selected": selected(config),
            "models": [option.as_dict() for option in options],
        }

    @app.post("/models/select")
    def select_model(request_body: ModelSelectRequest) -> Any:
        """Persist the owner's choice in ``chat.model`` and report the result.

        A model that cannot answer is refused with 409 rather than written, so
        the picker can never leave the app pointed at an unusable lane.
        """
        try:
            config = load_config(base / "config.json")
        except ConfigError as exc:
            return _error(503, "config_error", str(exc))

        choice = str(request_body.model or "").strip().lower()
        if choice not in CHAT_MODELS:
            return _error(
                400,
                "invalid_model",
                "Choose one of: " + ", ".join(CHAT_MODELS) + ".",
            )

        options = catalog(config, credential_vault)
        option = find(options, choice)
        if option is None or not option.available:
            return _error(
                409,
                "model_unavailable",
                option.detail if option is not None else "That model is not configured.",
            )

        try:
            chosen = write_selection(base / "config.json", choice)
        except (ConfigError, ValueError) as exc:
            return _error(500, "config_write_failed", str(exc))

        db.record_audit("model", "select", detail={"model": chosen})
        fresh = load_config(base / "config.json")
        return {
            "selected": selected(fresh),
            "models": [
                item.as_dict() for item in catalog(fresh, credential_vault)
            ],
        }

    @app.get("/home")
    def home() -> dict[str, Any]:
        """One aggregate read for the Home hub: brief, inbox, and recents."""
        db.expire_approvals()
        stats = memory_store.stats()
        proposals = memory_store.list(status="proposed", limit=12)
        approvals = db.list_approvals(status="pending", limit=12)
        mail_proposals = db.list_proposals(status="proposed", limit=12)
        needs = len(proposals) + len(approvals) + len(mail_proposals)

        if needs:
            parts: list[str] = []
            if mail_proposals:
                label = "mail proposal" if len(mail_proposals) == 1 else "mail proposals"
                parts.append(f"{len(mail_proposals)} {label}")
            if proposals:
                label = "memory proposal" if len(proposals) == 1 else "memory proposals"
                parts.append(f"{len(proposals)} {label}")
            if approvals:
                label = "pending action" if len(approvals) == 1 else "pending actions"
                parts.append(f"{len(approvals)} {label}")
            headline = (
                "One thing needs you."
                if needs == 1
                else f"{needs} things need you."
            )
            detail = "Review " + " and ".join(parts) + "."
        else:
            headline = "Nothing needs you right now."
            detail = (
                f"The brain holds {stats['confirmed']} confirmed "
                f"{'memory' if stats['confirmed'] == 1 else 'memories'} "
                f"across {len(stats['by_kind'])} "
                f"{'kind' if len(stats['by_kind']) == 1 else 'kinds'}. "
                "Capture something new or ask the Galaxy a question."
            )

        return {
            "status": status(),
            "brief": {
                "headline": headline,
                "detail": detail,
                "needs": needs,
                "generated_at": time.time(),
            },
            "needs_you": {
                "memories": proposals,
                "proposals": mail_proposals,
                "approvals": approvals,
                "count": needs,
            },
            "recent": {
                "memories": memory_store.timeline(status="confirmed", limit=8),
                "sessions": db.recent_sessions(limit=8),
                "mail": db.list_mail_threads(connector_id="gmail", limit=6),
                "audit": [
                    {key: value for key, value in event.items() if key != "detail"}
                    for event in db.list_audit(limit=10)
                ],
            },
            "stats": stats,
        }

    # ------------------------------------------------------------------
    # chat
    # ------------------------------------------------------------------
    @app.post("/chat")
    def chat_endpoint(request_body: ChatRequest, request: Request) -> dict[str, Any]:
        request_id = _request_id(request)
        granted = parse_permission(request_body.permission)
        try:
            if agent is not None:
                result = agent.ask(
                    request_body.question,
                    session_id=request_body.session_id,
                    granted=granted,
                    request_id=request_id,
                )
                payload = result.as_dict()
            else:
                plain = service.ask(
                    request_body.question,
                    session_id=request_body.session_id,
                )
                payload = {
                    "status": "ok",
                    "answer": plain.answer,
                    "nodes": plain.nodes,
                    "sources": plain.sources,
                    "session_id": plain.session_id,
                    "model": plain.model,
                    "lane": plain.lane,
                    "sensitivity": plain.sensitivity,
                    "memories_proposed": [
                        item.get("id") for item in plain.proposals
                    ],
                }
                if plain.truncated:
                    payload["truncated"] = True
        except Exception as exc:
            db.record_audit(
                "chat",
                "ask",
                status="error",
                permission=granted.value,
                request_id=request_id,
                session_id=request_body.session_id,
                detail={
                    "error": type(exc).__name__,
                    "message": str(exc)[:300],
                },
            )
            raise

        db.record_audit(
            "chat",
            "ask",
            status=str(payload.get("status") or "ok"),
            permission=granted.value,
            request_id=request_id,
            session_id=payload.get("session_id"),
            detail={
                "nodes": payload.get("nodes", []),
                "model": payload.get("model"),
                "chars": len(str(payload.get("answer") or "")),
                "tools": [item.get("name") for item in payload.get("tools", [])],
                "memories_proposed": payload.get("memories_proposed", []),
            },
        )
        return payload

    @app.post("/chat/stream")
    async def chat_stream(request_body: ChatRequest, request: Request):
        request_id = _request_id(request)
        granted = parse_permission(request_body.permission)

        async def events():
            status = "ok"
            detail: dict[str, Any] = {}
            session_id = request_body.session_id
            if agent is not None:
                stream = agent.stream(
                    request_body.question,
                    session_id=request_body.session_id,
                    granted=granted,
                    request_id=request_id,
                )
            else:
                stream = service.stream(
                    request_body.question,
                    session_id=request_body.session_id,
                )
            try:
                async for event in iterate_in_threadpool(stream):
                    if await request.is_disconnected():
                        break
                    if event.get("event") in {"start", "done"} and event.get("session_id"):
                        session_id = str(event["session_id"])
                    if event.get("event") == "done":
                        status = str(event.get("status") or "ok")
                        detail = {
                            "nodes": event.get("nodes", []),
                            "model": event.get("model"),
                            "chars": len(str(event.get("answer", ""))),
                            "tools": [
                                item.get("name")
                                for item in event.get("tools", [])
                                if isinstance(item, dict)
                            ],
                            "memories_proposed": event.get("memories_proposed", []),
                        }
                    yield _sse(event)
            except Exception as exc:
                status = "error"
                detail = {
                    "error": type(exc).__name__,
                    "message": str(exc)[:300],
                }
                yield _sse(
                    {
                        "event": "error",
                        "error": _error_code(exc),
                        "detail": str(exc),
                    }
                )
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        pass
                db.record_audit(
                    "chat",
                    "stream",
                    status=status,
                    permission=granted.value,
                    request_id=request_id,
                    session_id=session_id,
                    detail=detail,
                )

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------------
    # vault actions
    # ------------------------------------------------------------------
    @app.post("/remember")
    def remember_endpoint(request_body: RememberRequest, request: Request):
        try:
            result = remember_capture(
                base,
                request_body.text,
                source=request_body.source,
            )
        except ValueError as exc:
            return _error(400, "bad_capture", str(exc))
        memories: list[dict[str, Any]] = []
        try:
            memories = memory_store.remember_explicit(
                request_body.text,
                source="capture",
                source_ref=f"notes/{result.path}",
            )
        except ValueError:
            # A credential-shaped capture still belongs in the vault, but it
            # must never become long-term memory.
            memories = []
        db.record_audit(
            "vault",
            "remember",
            request_id=_request_id(request),
            detail={
                "path": result.path,
                "title": result.title,
                "memories": [item.get("id") for item in memories],
            },
        )
        return _capture_payload(result, memories)

    @app.post("/append")
    def append_endpoint(request_body: AppendRequest, request: Request):
        try:
            result = append_capture(
                base,
                request_body.text,
                path=request_body.path,
                last=request_body.last,
            )
        except ValueError as exc:
            return _error(400, "bad_capture", str(exc))
        db.record_audit(
            "vault",
            "append",
            request_id=_request_id(request),
            detail={"path": result.path, "title": result.title},
        )
        return _capture_payload(result)

    @app.post("/rename")
    def rename_endpoint(request_body: RenameRequest, request: Request):
        try:
            result = rename_capture(
                base,
                request_body.title,
                path=request_body.path,
                last=request_body.last,
            )
        except ValueError as exc:
            return _error(400, "bad_capture", str(exc))
        db.record_audit(
            "vault",
            "rename",
            request_id=_request_id(request),
            detail={"path": result.path, "title": result.title},
        )
        return _capture_payload(result)

    @app.post("/forget")
    def forget_endpoint(request_body: ForgetRequest, request: Request):
        if request_body.confirm is not True:
            return _error(
                400,
                "confirmation_required",
                "Deleting a capture needs confirmation.",
            )
        try:
            result = forget_capture(
                base,
                path=request_body.path,
                last=request_body.last,
            )
        except ValueError as exc:
            return _error(400, "bad_capture", str(exc))
        db.record_audit(
            "vault",
            "forget",
            request_id=_request_id(request),
            detail={"path": result.path, "title": result.title},
        )
        return _capture_payload(result)

    # ------------------------------------------------------------------
    # memory
    # ------------------------------------------------------------------
    @app.get("/memory")
    def list_memory(
        status: str | None = None,
        kind: str | None = None,
        pinned: bool | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        return {
            "memories": memory_store.list(
                status=status,
                kind=kind,
                pinned=pinned,
                limit=limit,
            ),
            "stats": memory_store.stats(),
        }

    @app.get("/memory/stats")
    def memory_stats() -> dict[str, Any]:
        return memory_store.stats()

    @app.get("/memory/proposals")
    def memory_proposals(limit: int = 100) -> dict[str, Any]:
        return {
            "memories": memory_store.list(status="proposed", limit=limit),
            "stats": memory_store.stats(),
        }

    @app.get("/memory/search")
    def memory_search(
        q: str = "",
        limit: int = 12,
        status: str | None = "confirmed",
        kind: str | None = None,
    ) -> dict[str, Any]:
        return {
            "query": q,
            "memories": memory_store.search(
                q,
                limit=limit,
                status=status,
                kind=kind,
            ),
        }

    @app.get("/memory/graph")
    def memory_graph(status: str | None = None, limit: int = 500) -> dict[str, Any]:
        return memory_store.graph(status=status, limit=limit)

    @app.get("/memory/timeline")
    def memory_timeline(status: str | None = None, limit: int = 120) -> dict[str, Any]:
        return {"memories": memory_store.timeline(status=status, limit=limit)}

    @app.post("/memory")
    def create_memory(body: MemoryCreate, request: Request) -> Any:
        try:
            item = memory_store.add(
                body.content,
                kind=body.kind,
                status=body.status,
                source=body.source,
                source_ref=body.source_ref,
                confidence=body.confidence,
                sensitivity=body.sensitivity,
                entities=body.entities or None,
                pinned=body.pinned,
            )
        except ValueError as exc:
            return _error(400, "bad_memory", str(exc))
        db.record_audit(
            "memory",
            "create",
            status=item.get("status", "proposed"),
            request_id=_request_id(request),
            detail={"memory_id": item.get("id"), "kind": item.get("kind")},
        )
        return {"memory": item}

    @app.post("/memory/propose")
    def propose_memory(body: MemoryPropose, request: Request) -> Any:
        try:
            items = memory_store.propose_from_text(
                body.text,
                source=body.source,
                source_ref=body.source_ref,
            )
        except ValueError as exc:
            return _error(400, "bad_memory", str(exc))
        db.record_audit(
            "memory",
            "propose",
            request_id=_request_id(request),
            detail={"count": len(items), "ids": [item.get("id") for item in items]},
        )
        return {"memories": items, "count": len(items)}

    @app.post("/memory/remember")
    def remember_memory(body: MemoryRemember, request: Request) -> Any:
        try:
            items = memory_store.remember_explicit(
                body.text,
                source=body.source,
                source_ref=body.source_ref,
            )
        except ValueError as exc:
            return _error(400, "bad_memory", str(exc))
        db.record_audit(
            "memory",
            "remember",
            request_id=_request_id(request),
            detail={"count": len(items), "ids": [item.get("id") for item in items]},
        )
        return {"memories": items, "count": len(items)}

    @app.post("/memory/ingest")
    def ingest_memory(request: Request) -> dict[str, Any]:
        result = memory_store.ingest_notes(load_notes())
        db.record_audit(
            "memory",
            "ingest",
            request_id=_request_id(request),
            detail=result,
        )
        return {"ok": True, **result}

    @app.post("/memory/consolidate")
    def consolidate_memory(request: Request) -> dict[str, Any]:
        result = memory_store.consolidate()
        db.record_audit(
            "memory",
            "consolidate",
            request_id=_request_id(request),
            detail=result,
        )
        return {"ok": True, **result}

    @app.get("/memory/{memory_id}")
    def get_memory(memory_id: str) -> Any:
        item = memory_store.get(memory_id)
        if item is None:
            return _error(404, "not_found", "No such memory.")
        return {"memory": item, "related": memory_store.related(memory_id)}

    @app.post("/memory/{memory_id}/confirm")
    def confirm_memory(memory_id: str, request: Request) -> Any:
        item = memory_store.confirm(memory_id)
        if item is None:
            return _error(404, "not_found", "No such memory.")
        db.record_audit(
            "memory",
            "confirm",
            request_id=_request_id(request),
            detail={"memory_id": memory_id},
        )
        return {"memory": item}

    @app.post("/memory/{memory_id}/reject")
    def reject_memory(memory_id: str, request: Request) -> Any:
        item = memory_store.reject(memory_id)
        if item is None:
            return _error(404, "not_found", "No such memory.")
        db.record_audit(
            "memory",
            "reject",
            request_id=_request_id(request),
            detail={"memory_id": memory_id},
        )
        return {"memory": item}

    @app.patch("/memory/{memory_id}")
    def update_memory(memory_id: str, body: MemoryUpdate, request: Request) -> Any:
        changes = body.model_dump(exclude_unset=True)
        try:
            item = memory_store.update(memory_id, **changes)
        except ValueError as exc:
            return _error(400, "bad_memory", str(exc))
        if item is None:
            return _error(404, "not_found", "No such memory.")
        db.record_audit(
            "memory",
            "update",
            request_id=_request_id(request),
            detail={"memory_id": memory_id, "fields": sorted(changes)},
        )
        return {"memory": item}

    @app.post("/memory/{memory_id}/forget")
    def forget_memory(
        memory_id: str,
        body: MemoryForget,
        request: Request,
    ) -> Any:
        if body.confirm is not True:
            return _error(
                400,
                "confirmation_required",
                "Forgetting a memory needs confirmation.",
            )
        removed = memory_store.forget(memory_id)
        if not removed:
            return _error(404, "not_found", "No such memory.")
        db.record_audit(
            "memory",
            "forget",
            request_id=_request_id(request),
            detail={"memory_id": memory_id},
        )
        return {"ok": True, "forgotten": memory_id}

    # ------------------------------------------------------------------
    # sessions, tools, audit
    # ------------------------------------------------------------------
    @app.get("/sessions/{session_id}")
    def session_history(session_id: str):
        if not SESSION_RE.match(session_id):
            return _error(400, "bad_request", "That is not a valid session id.")
        return {
            "session_id": session_id,
            "messages": db.history(session_id),
        }

    @app.get("/tools")
    def list_tools(permission: str = "read") -> dict[str, Any]:
        granted = parse_permission(permission)
        return {
            "permission": granted.value,
            "tools": tools.list(granted),
        }

    @app.post("/tools/invoke")
    def invoke_tool(request_body: ToolInvokeRequest, request: Request) -> dict[str, Any]:
        granted = parse_permission(request_body.permission)
        request_id = _request_id(request)
        try:
            with tool_context(granted, request_id):
                result = tools.invoke(
                    request_body.name,
                    request_body.arguments,
                    granted=granted,
                    approved=False,
                    request_id=request_id,
                )
        except (ToolNotFound, PermissionDenied, ApprovalRequired, ToolInputError) as exc:
            db.record_audit(
                "tool",
                request_body.name,
                status="error",
                permission=granted.value,
                request_id=request_id,
                detail={
                    "error": type(exc).__name__,
                    "message": str(exc)[:300],
                },
            )
            raise
        return {
            "ok": True,
            "tool": request_body.name,
            "permission": granted.value,
            "result": result,
        }

    @app.get("/agents")
    def list_agents() -> dict[str, Any]:
        return {"agents": agent_registry.list()}

    @app.get("/agents/{name}")
    def get_agent(name: str) -> Any:
        try:
            spec = agent_registry.get(name)
        except ToolNotFound:
            return _error(404, "not_found", "No such agent.")
        return {"agent": spec.as_dict()}

    @app.get("/integrations")
    def list_integrations() -> dict[str, Any]:
        return {
            "integrations": (
                integration_manager.status() if integration_manager is not None else []
            )
        }

    @app.get("/integrations/{name}")
    def get_integration(name: str) -> Any:
        if integration_manager is None:
            return _error(404, "not_found", "No such integration.")
        for item in integration_manager.status():
            if item["name"] == str(name).strip().lower():
                return {"integration": item}
        return _error(404, "not_found", "No such integration.")

    @app.get("/connectors")
    def list_connectors() -> dict[str, Any]:
        return {
            "connectors": connector_registry.status(),
            "credentials": connector_registry.credentials(credential_vault),
            "vault": {
                "name": getattr(credential_vault, "name", "unknown"),
                "persistent": bool(credential_vault.available()),
            },
        }

    @app.get("/connectors/{connector_id}")
    def get_connector(connector_id: str) -> Any:
        connector = connector_registry.find(connector_id)
        if connector is None:
            return _error(404, "not_found", "No such connector.")
        return {"connector": connector.status()}

    # ------------------------------------------------------------------
    # email (Phase 2E.1)
    # ------------------------------------------------------------------
    @app.post("/connectors/{connector_id}/sync")
    def sync_connector(
        connector_id: str,
        request_body: MailSyncRequest,
        request: Request,
    ) -> Any:
        """Poll one read-only connector and return proposals.

        A misconfiguration is the owner's to fix, so it is a 409 with the exact
        next action rather than a 500.  A provider or network failure is a 502
        and never a reason to retry automatically.
        """
        if connector_id != "gmail":
            return _error(
                404,
                "not_found",
                "Only the read-only Gmail connector can sync in this phase.",
            )
        request_id = _request_id(request)
        try:
            result = mailbox.sync(force=request_body.force)
        except ConfigError as exc:
            db.record_audit(
                "mail", "sync", status="error", request_id=request_id,
                detail={"error": "config", "message": str(exc)[:300]},
            )
            return _error(409, "mail_not_configured", str(exc))
        except CredentialError as exc:
            db.record_audit(
                "mail", "sync", status="error", request_id=request_id,
                detail={"error": "credential", "message": str(exc)[:300]},
            )
            return _error(409, "credential_missing", str(exc))
        except RateLimited as exc:
            return _error(429, "rate_limited", str(exc))
        except ConnectorError as exc:
            db.record_audit(
                "mail", "sync", status="error", request_id=request_id,
                detail={"error": "connector", "message": str(exc)[:300]},
            )
            return _error(502, "connector_error", str(exc))
        return {"ok": True, "session_id": None, **result}

    @app.get("/connectors/{connector_id}/sources")
    def list_connector_sources(connector_id: str, limit: int = 50) -> Any:
        if connector_registry.find(connector_id) is None:
            return _error(404, "not_found", "No such connector.")
        return {
            "connector": connector_id,
            "sources": db.list_sources(connector_id=connector_id, limit=limit),
        }

    @app.get("/mail/threads")
    def list_mail_threads(limit: int = 30) -> dict[str, Any]:
        return {
            "threads": mailbox.threads(limit=limit),
            "mailbox": mailbox.status(),
        }

    @app.get("/mail/messages/{message_id}")
    def get_mail_message(message_id: str) -> Any:
        try:
            return mailbox.message(message_id)
        except KeyError:
            return _error(404, "not_found", "No such cached message.")
        except ConfigError as exc:
            # The ciphertext belongs to another user or machine; say so plainly
            # instead of returning a 500 or nonsense.
            return _error(409, "cache_not_readable", str(exc))

    @app.get("/proposals")
    def list_proposals(status: str | None = "proposed", limit: int = 50) -> dict[str, Any]:
        return {
            "proposals": mailbox.proposals(status=status, limit=limit),
            "counts": {
                "proposed": db.count_proposals("proposed"),
                "confirmed": db.count_proposals("confirmed"),
                "rejected": db.count_proposals("rejected"),
            },
        }

    @app.get("/proposals/{proposal_id}")
    def get_proposal(proposal_id: str) -> Any:
        row = db.get_proposal(proposal_id)
        if row is None:
            return _error(404, "not_found", "No such proposal.")
        return {"proposal": row}

    def _decide_proposal(proposal_id: str, status: str, request: Request) -> Any:
        row = db.get_proposal(proposal_id)
        if row is None:
            return _error(404, "not_found", "No such proposal.")
        updated = db.decide_proposal(proposal_id, status=status)
        db.record_audit(
            "mail",
            f"proposal_{'confirm' if status == 'confirmed' else 'reject'}",
            request_id=_request_id(request),
            detail={
                "proposal_id": proposal_id,
                "kind": row.get("kind"),
                "source_id": row.get("source_id"),
            },
        )
        return {"proposal": updated}

    @app.post("/proposals/{proposal_id}/confirm")
    def confirm_proposal(proposal_id: str, request: Request) -> Any:
        return _decide_proposal(proposal_id, "confirmed", request)

    @app.post("/proposals/{proposal_id}/reject")
    def reject_proposal(proposal_id: str, request: Request) -> Any:
        return _decide_proposal(proposal_id, "rejected", request)

    @app.post("/cache/purge")
    def purge_cache(request: Request) -> dict[str, Any]:
        """Enforce the retention window now (FR-P7)."""
        result = mailbox.purge()
        result["request_id"] = _request_id(request)
        return result

    @app.get("/approvals")
    def list_approvals(status: str | None = None, limit: int = 50) -> dict[str, Any]:
        return {"approvals": db.list_approvals(status=status, limit=limit)}

    @app.get("/approvals/{approval_id}")
    def get_approval(approval_id: str) -> Any:
        row = db.get_approval(approval_id)
        if row is None:
            return _error(404, "not_found", "No such approval.")
        return {"approval": row}

    @app.post("/approvals/{approval_id}")
    def decide_approval(
        approval_id: str,
        request_body: ApprovalDecision,
        request: Request,
    ) -> Any:
        if agent is None:
            return _error(503, "not_available", "The orchestrator is not available.")
        try:
            result = agent.resume_result(
                approval_id,
                approve=request_body.approve,
                request_id=_request_id(request),
            )
        except ValueError as exc:
            return _error(400, "bad_request", str(exc))
        return result.as_dict()

    @app.get("/audit")
    def audit_log(limit: int = 50, event: str | None = None) -> dict[str, Any]:
        return {"events": db.list_audit(limit=limit, event=event)}

    @app.get("/audit/verify")
    def audit_verify() -> dict[str, Any]:
        """Recompute the hash chain and report the first break (OBS-04)."""
        return db.verify_audit_chain()

    # ------------------------------------------------------------------
    # autonomy control (M0: pause state before any scheduler exists)
    # ------------------------------------------------------------------
    @app.get("/autonomy")
    def autonomy() -> dict[str, Any]:
        state = read_pause(base)
        return {
            "paused": state is not None,
            "reason": state.get("reason") if state else None,
            "paused_at": state.get("paused_at") if state else None,
            "version": VERSION,
            "schema_version": SCHEMA_VERSION,
            "pending_approvals": db.count_approvals(),
            "database": str(db.path),
        }

    @app.post("/autonomy/pause")
    def pause_autonomy(
        request_body: AutonomyCommand,
        request: Request,
    ) -> Any:
        """Stop scheduling and new steps; leave the UI and approvals open."""
        state = set_pause(base, paused=True, reason=request_body.reason)
        db.record_audit(
            "autonomy",
            "pause",
            actor="owner",
            reason_code="autonomy_pause",
            request_id=_request_id(request),
            evidence={"paused_at": state["paused_at"]},
            detail={"reason": request_body.reason[:500]},
        )
        return autonomy()

    @app.post("/autonomy/resume")
    def resume_autonomy(
        request_body: AutonomyCommand,
        request: Request,
    ) -> Any:
        """Resume after a pause; a reason is mandatory and audited."""
        if not request_body.reason.strip():
            return _error(400, "reason_required", "Resume requires a reason.")
        set_pause(base, paused=False, reason=request_body.reason)
        db.record_audit(
            "autonomy",
            "resume",
            actor="owner",
            reason_code="autonomy_resume",
            request_id=_request_id(request),
            detail={"reason": request_body.reason[:500]},
        )
        return autonomy()

    @app.post("/rebuild")
    def rebuild(request: Request) -> dict[str, Any]:
        notes = build.discover_notes()
        links = build.build_graph(notes)
        build.write_output(notes, links)
        payload = build.graph_payload(notes, links)
        db.record_audit(
            "vault",
            "rebuild",
            request_id=_request_id(request),
            detail={"notes": len(notes), "links": len(links)},
        )
        return {
            "ok": True,
            "notes": len(notes),
            "links": len(links),
            "graph": payload,
        }

    # ------------------------------------------------------------------
    # static viewer (mounted last so API routes win)
    # ------------------------------------------------------------------
    if viewer.is_dir():
        app.mount("/", StaticFiles(directory=str(viewer), html=True), name="viewer")

    return app
