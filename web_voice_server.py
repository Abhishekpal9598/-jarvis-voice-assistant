import asyncio
import contextlib
import functools
import logging
import os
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
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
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
HOST = "127.0.0.1"
PORT = int(os.getenv("VOICE_UI_PORT", "8000"))
BROWSER_TOKEN_TTL_SECONDS = 3600
ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost"}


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


def _is_allowed_local_request(request: Request) -> bool:
    """Restrict requests to same-origin local loopback hosts."""
    host_header = (request.headers.get("host") or "").strip()
    parsed_host = urlparse(f"http://{host_header}")
    if parsed_host.hostname not in ALLOWED_LOCAL_HOSTS:
        return False
    if parsed_host.port is not None and parsed_host.port != PORT:
        return False

    origin = (request.headers.get("origin") or "").strip()
    if origin:
        parsed_origin = urlparse(origin)
        if parsed_origin.hostname not in ALLOWED_LOCAL_HOSTS:
            return False
        if parsed_origin.port != PORT:
            return False

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return False

    return True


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


class DirectAgentManager:
    """Manages a single direct-mode agent session inside Uvicorn's event loop."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._ctx: Optional[JobContext] = None
        self._room_id: Optional[str] = (os.getenv("VIDEOSDK_ROOM_ID") or "").strip() or None

    async def _resolve_room_id(self) -> str:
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
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Direct agent task exited with error: %s", exc, exc_info=exc)

    async def start_for_browser(self) -> tuple[str, str, str]:
        async with self._lock:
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

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()


agent_manager = DirectAgentManager()


async def index(_: Request) -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


async def create_session(request: Request) -> JSONResponse:
    if not _is_allowed_local_request(request):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    try:
        room_id, token, participant_id = await agent_manager.start_for_browser()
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
    if not _is_allowed_local_request(request):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    await agent_manager.stop()
    return JSONResponse({"status": "disconnected"})


@contextlib.asynccontextmanager
async def lifespan(_: Starlette):
    try:
        yield
    finally:
        await agent_manager.stop()


app = Starlette(
    routes=[
        Route("/", index, methods=["GET"]),
        Route("/api/session", create_session, methods=["POST"]),
        Route("/api/disconnect", disconnect_session, methods=["POST"]),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ],
    lifespan=lifespan,
)


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
