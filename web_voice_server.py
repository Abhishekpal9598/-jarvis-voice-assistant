import asyncio
import base64
import contextlib
import functools
import logging
import os
import secrets
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import google.genai.live as genai_live
import jwt
import requests
import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from main import start_session
from videosdk.agents.job import (
    JobContext,
    RoomOptions,
    _enter_session_scope,
    _exit_session_scope,
    _reset_current_job_context,
    _set_current_job_context,
)
from videosdk.agents.utils import resolve_videosdk_auth_token

logger = logging.getLogger("jarvis.web_voice_server")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def _resolve_port() -> int:
    raw_port = (os.getenv("PORT") or os.getenv("VOICE_UI_PORT") or "8000").strip()
    return int(raw_port)


HOST = (os.getenv("HOST") or "0.0.0.0").strip()
PORT = _resolve_port()
BROWSER_TOKEN_TTL_SECONDS = 3600
ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost"}
BASIC_AUTH_CHALLENGE = 'Basic realm="Jarvis Voice Assistant"'


def _configure_gemini_ws_happy_eyeballs(delay_seconds: float = 0.25) -> None:
    """Enable Happy Eyeballs on Gemini Live WebSocket connects to avoid IPv6 stalls."""
    orig_ws_connect = genai_live.ws_connect
    if getattr(orig_ws_connect, "_happy_eyeballs_patched", False):
        return

    @functools.wraps(orig_ws_connect)
    def _ws_connect_with_happy_eyeballs(*args, **kwargs):
        if kwargs.get("sock") is None and not kwargs.get("unix", False):
            kwargs.setdefault("happy_eyeballs_delay", delay_seconds)
        return orig_ws_connect(*args, **kwargs)

    _ws_connect_with_happy_eyeballs._happy_eyeballs_patched = True
    genai_live.ws_connect = _ws_connect_with_happy_eyeballs


_configure_gemini_ws_happy_eyeballs()


def _default_port_for_scheme(scheme: str) -> Optional[int]:
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _is_production_env() -> bool:
    if (os.getenv("PUBLIC_ORIGIN") or "").strip() or (os.getenv("ALLOWED_HOSTS") or "").strip():
        return True
    if (os.getenv("PORT") or "").strip():
        return True
    for marker in (
        "RENDER",
        "RAILWAY_ENVIRONMENT",
        "RAILWAY_PUBLIC_DOMAIN",
        "FLY_APP_NAME",
        "K_SERVICE",
    ):
        if (os.getenv(marker) or "").strip():
            return True
    env_name = (os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or "").strip().lower()
    return env_name in {"prod", "production"}


def _get_public_origin_spec() -> Optional[tuple[str, str, int]]:
    raw_origin = (os.getenv("PUBLIC_ORIGIN") or "").strip().rstrip("/")
    if not raw_origin:
        return None
    parsed = urlparse(raw_origin)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not hostname:
        return None
    port = parsed.port if parsed.port is not None else _default_port_for_scheme(scheme)
    if port is None:
        return None
    return scheme, hostname, port


def _get_allowed_host_entries() -> dict[str, Optional[int]]:
    entries: dict[str, Optional[int]] = {}
    raw_hosts = (os.getenv("ALLOWED_HOSTS") or "").strip()
    for item in raw_hosts.split(","):
        token = item.strip()
        if not token:
            continue
        parsed = urlparse(f"http://{token}")
        hostname = (parsed.hostname or "").lower()
        if hostname:
            entries[hostname] = parsed.port
    return entries


def _is_allowed_request(request: Request) -> bool:
    """Restrict requests to configured public HTTPS origins/hosts or local loopback hosts."""
    host_header = (request.headers.get("host") or "").strip()
    if not host_header or any(ch in host_header for ch in ("/", "\\", "@", " ")):
        return False

    parsed_host = urlparse(f"http://{host_header}")
    if parsed_host.username or parsed_host.password or parsed_host.path or parsed_host.query:
        return False

    req_hostname = (parsed_host.hostname or "").lower()
    req_port = parsed_host.port
    if not req_hostname:
        return False

    active_port = _resolve_port()
    public_origin = _get_public_origin_spec()
    allowed_hosts = _get_allowed_host_entries()

    is_local_host = req_hostname in ALLOWED_LOCAL_HOSTS and (
        req_port is None or req_port == active_port
    )
    is_public_origin_host = (
        public_origin is not None
        and req_hostname == public_origin[1]
        and (req_port is None or req_port == public_origin[2])
    )
    is_explicit_allowed_host = req_hostname in allowed_hosts and (
        req_port is None
        or (
            allowed_hosts[req_hostname] is not None
            and req_port == allowed_hosts[req_hostname]
        )
        or (allowed_hosts[req_hostname] is None and req_port in {80, 443})
    )

    if not (is_local_host or is_public_origin_host or is_explicit_allowed_host):
        return False

    origin = (request.headers.get("origin") or "").strip()
    if origin:
        parsed_origin = urlparse(origin)
        orig_scheme = (parsed_origin.scheme or "").lower()
        orig_host = (parsed_origin.hostname or "").lower()
        if (
            orig_scheme not in {"http", "https"}
            or not orig_host
            or parsed_origin.path not in {"", "/"}
            or parsed_origin.query
            or parsed_origin.fragment
            or parsed_origin.username
            or parsed_origin.password
        ):
            return False

        if orig_host != req_hostname:
            return False

        orig_effective_port = (
            parsed_origin.port
            if parsed_origin.port is not None
            else _default_port_for_scheme(orig_scheme)
        )

        if is_public_origin_host and public_origin is not None:
            if orig_scheme != public_origin[0] or orig_effective_port != public_origin[2]:
                return False
        elif is_explicit_allowed_host:
            expected_port = (
                allowed_hosts[req_hostname]
                if allowed_hosts[req_hostname] is not None
                else 443
            )
            if orig_scheme != "https" or orig_effective_port != expected_port:
                return False
        elif is_local_host:
            if orig_scheme != "http" or orig_effective_port != active_port:
                return False

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return False

    return True


def _get_configured_basic_credentials() -> tuple[str, str]:
    username = os.getenv("ACCESS_USERNAME") or ""
    password = os.getenv("ACCESS_PASSWORD") or ""
    return username, password


def _unauthorized_response(is_api: bool) -> Response:
    headers = {"WWW-Authenticate": BASIC_AUTH_CHALLENGE}
    if is_api:
        return JSONResponse({"error": "Unauthorized"}, status_code=401, headers=headers)
    return Response("Unauthorized", status_code=401, headers=headers)


def _authorize_request(request: Request) -> Optional[Response]:
    """Validate HTTP Basic Auth credentials; fail safely if production credentials are missing."""
    expected_user, expected_pass = _get_configured_basic_credentials()
    is_api = request.url.path.startswith("/api/")

    if not expected_user or not expected_pass:
        if expected_user or expected_pass or _is_production_env():
            return JSONResponse(
                {"error": "Server authentication is not configured."},
                status_code=503,
            )
        return None

    auth_header = (request.headers.get("authorization") or "").strip()
    scheme, sep, encoded = auth_header.partition(" ")
    if not sep or scheme.lower() != "basic" or not encoded.strip():
        return _unauthorized_response(is_api)

    try:
        decoded_bytes = base64.b64decode(encoded.strip(), validate=True)
        decoded_text = decoded_bytes.decode("utf-8")
    except Exception:
        return _unauthorized_response(is_api)

    provided_user, colon, provided_pass = decoded_text.partition(":")
    if not colon:
        return _unauthorized_response(is_api)

    user_ok = secrets.compare_digest(
        provided_user.encode("utf-8"),
        expected_user.encode("utf-8"),
    )
    pass_ok = secrets.compare_digest(
        provided_pass.encode("utf-8"),
        expected_pass.encode("utf-8"),
    )
    if not (user_ok and pass_ok):
        return _unauthorized_response(is_api)

    return None


def _mint_browser_rtc_token(
    room_id: str,
    participant_id: str,
    ttl_seconds: int = BROWSER_TOKEN_TTL_SECONDS,
) -> str:
    """Mint a short-lived, room-scoped VideoSDK RTC JWT for the browser client."""
    api_key = (os.getenv("VIDEOSDK_API_KEY") or "").strip()
    secret = (os.getenv("VIDEOSDK_SECRET_KEY") or "").strip()
    if not api_key or not secret:
        raise RuntimeError(
            "VIDEOSDK_API_KEY and VIDEOSDK_SECRET_KEY are required to mint browser tokens."
        )

    now = int(time.time())
    payload = {
        "apikey": api_key,
        "permissions": ["allow_join"],
        "version": 2,
        "roomId": room_id,
        "participantId": participant_id,
        "roles": ["rtc"],
        "iat": now,
        "exp": now + ttl_seconds,
    }
    token = jwt.encode(payload, secret, algorithm="HS256")
    return token.decode("utf-8") if isinstance(token, bytes) else token


def _create_videosdk_room_sync(server_token: str) -> str:
    """Create a VideoSDK room using the server-side auth token."""
    response = requests.post(
        "https://api.videosdk.live/v2/rooms",
        headers={"Authorization": server_token},
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    room_id = data.get("roomId")
    if not room_id:
        raise RuntimeError("VideoSDK room creation response did not include roomId.")
    return room_id


class SessionAlreadyActiveError(RuntimeError):
    """Raised when a browser tries to start a session while one is already active."""


class DirectAgentManager:
    """Manages a single direct-mode agent session inside Uvicorn's event loop."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._ctx: Optional[JobContext] = None
        self._configured_room_id: Optional[str] = (
            os.getenv("VIDEOSDK_ROOM_ID") or ""
        ).strip() or None
        self._room_id: Optional[str] = self._configured_room_id

    async def _resolve_room_id(self) -> str:
        if self._configured_room_id:
            return self._configured_room_id
        if self._room_id:
            return self._room_id

        server_token = resolve_videosdk_auth_token()
        if not server_token:
            raise RuntimeError(
                "VideoSDK server credentials are not configured in the environment."
            )

        self._room_id = await asyncio.to_thread(_create_videosdk_room_sync, server_token)
        return self._room_id

    async def _run_agent_lifecycle(self, ctx: JobContext) -> None:
        ctx_token = _set_current_job_context(ctx)
        scope_token = _enter_session_scope()
        try:
            await start_session(ctx)
        finally:
            try:
                await ctx.shutdown()
            except Exception:
                logger.exception("Error during JobContext shutdown")
            _exit_session_scope(scope_token)
            _reset_current_job_context(ctx_token)

    def _on_task_done(self, task: asyncio.Task) -> None:
        if self._task is task:
            self._task = None
            self._ctx = None
            self._room_id = self._configured_room_id
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Direct agent task exited with error: %s", exc, exc_info=exc)

    async def start_for_browser(self) -> tuple[str, str, str]:
        async with self._lock:
            if self._task is not None and not self._task.done():
                raise SessionAlreadyActiveError("A voice session is already active.")

            await self._stop_unlocked()

            room_id = await self._resolve_room_id()
            loop = asyncio.get_running_loop()
            room_options = RoomOptions(
                room_id=room_id,
                playground=False,
                auto_end_session=True,
                session_timeout_seconds=5,
                no_participant_timeout_seconds=90,
            )
            ctx = JobContext(room_options=room_options, loop=loop)
            task = asyncio.create_task(self._run_agent_lifecycle(ctx))
            task.add_done_callback(self._on_task_done)

            self._ctx = ctx
            self._task = task

            join_waiter = asyncio.create_task(ctx.wait_for_meeting_joined(timeout=20.0))
            try:
                done, _ = await asyncio.wait(
                    {join_waiter, task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not join_waiter.done():
                    join_waiter.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await join_waiter

            if task in done:
                exc = task.exception() if not task.cancelled() else None
                await self._stop_unlocked()
                raise RuntimeError(
                    f"Agent session failed before joining the room: {exc}"
                    if exc
                    else "Agent session exited before joining the room."
                )

            if not join_waiter.result():
                await self._stop_unlocked()
                raise RuntimeError("Timed out waiting for agent to join the VideoSDK room.")

            participant_id = f"browser-{uuid.uuid4().hex[:12]}"
            browser_token = _mint_browser_rtc_token(
                room_id=room_id,
                participant_id=participant_id,
            )
            return room_id, browser_token, participant_id

    async def _stop_unlocked(self) -> None:
        task = self._task
        ctx = self._ctx
        self._task = None
        self._ctx = None

        if ctx is not None and ctx.room is not None and hasattr(ctx.room, "force_end_session"):
            try:
                await asyncio.wait_for(
                    ctx.room.force_end_session("manual_hangup"),
                    timeout=5.0,
                )
            except Exception:
                logger.exception("Error ending active room session")

        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10.0)
            except asyncio.TimeoutError:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            except Exception:
                logger.exception("Error while waiting for agent task cleanup")

        self._room_id = self._configured_room_id

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()


agent_manager = DirectAgentManager()


async def healthz(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"}, status_code=200)


async def index(_: Request) -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


async def create_session(request: Request) -> JSONResponse:
    if not _is_allowed_request(request):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    try:
        room_id, token, participant_id = await agent_manager.start_for_browser()
    except SessionAlreadyActiveError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except Exception as exc:
        logger.exception("Failed to initialize voice session")
        return JSONResponse(
            {"error": str(exc) or "Failed to initialize voice session."},
            status_code=500,
        )

    return JSONResponse(
        {
            "roomId": room_id,
            "token": token,
            "participantId": participant_id,
        }
    )


async def disconnect_session(request: Request) -> JSONResponse:
    if not _is_allowed_request(request):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    await agent_manager.stop()
    return JSONResponse({"status": "disconnected"})


@contextlib.asynccontextmanager
async def lifespan(_: Starlette):
    expected_user, expected_pass = _get_configured_basic_credentials()
    if bool(expected_user) != bool(expected_pass):
        raise RuntimeError(
            "Both ACCESS_USERNAME and ACCESS_PASSWORD must be configured together."
        )
    if _is_production_env() and (not expected_user or not expected_pass):
        raise RuntimeError(
            "ACCESS_USERNAME and ACCESS_PASSWORD must be configured in production."
        )

    try:
        yield
    finally:
        await agent_manager.stop()


app = Starlette(
    routes=[
        Route("/healthz", healthz, methods=["GET"]),
        Route("/", index, methods=["GET"]),
        Route("/api/session", create_session, methods=["POST"]),
        Route("/api/disconnect", disconnect_session, methods=["POST"]),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ],
    lifespan=lifespan,
)


async def enforce_origin_and_auth(request: Request, call_next):
    if request.url.path == "/healthz" and request.method in {"GET", "HEAD"}:
        return await call_next(request)

    if not _is_allowed_request(request):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    auth_response = _authorize_request(request)
    if auth_response is not None:
        return auth_response

    return await call_next(request)


app.add_middleware(BaseHTTPMiddleware, dispatch=enforce_origin_and_auth)


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, proxy_headers=True, log_level="info")
