"""
The widget's way in: a small server on port 9000 that Claude connects to. It
is the only part of SmartScheduler with a public address.

It can read what the widget shows, finish a task or a habit, run the timer
(start, break, more time, stop for today) and undo. It never opens a task file.
It asks the app (port 8000, which only listens inside this machine) through
eight fixed addresses.

Who gets in:
  1. Only Claude's own servers may reach anything but the sign-in pages.
  2. Google says who is signing in, and only CONNECTOR_EMAIL is let through.
     That is checked at sign-in and again on every request.
  3. Sign-in can only hand its result to Claude.

start.py runs it as a user that can't read the vault or the Google Calendar
sign-in. Its packages (connector-requirements.txt) are kept apart from the
app's, because the two need different versions.
"""

import ipaddress
import json
import os
from typing import Annotated

import httpx2
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.providers.google import GoogleTokenVerifier
from mcp.server.auth.provider import TokenError
from pydantic import Field

APP_URL = os.environ.get("CONNECTOR_APP", "http://127.0.0.1:8000")
EMAIL = os.environ["CONNECTOR_EMAIL"].strip().lower()
CLIENT_ID = os.environ["CONNECTOR_GOOGLE_ID"].strip()
CLIENT_SECRET = os.environ["CONNECTOR_GOOGLE_SECRET"].strip()
PUBLIC_URL = os.environ.get("CONNECTOR_URL") or f"https://{os.environ['FLY_APP_NAME']}.fly.dev"

EMAIL_SCOPE = "https://www.googleapis.com/auth/userinfo.email"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"

# Where Claude's connectors call from, as published at
# https://platform.claude.com/docs/en/api/ip-addresses (checked 2026-12-23).
# Every Claude user shares these, so this is an extra lock, never the only one.
CLAUDE_SERVERS = [
    ipaddress.ip_network(n) for n in ("160.79.104.0/21", "153.61.216.0/21")
]
# Pages your own browser opens while signing in
SIGN_IN_PAGES = {"/authorize", "/consent", "/auth/callback"}
MAX_BODY = 200_000

if "@" not in EMAIL or not CLIENT_ID or not CLIENT_SECRET:
    raise SystemExit("CONNECTOR_EMAIL, CONNECTOR_GOOGLE_ID and CONNECTOR_GOOGLE_SECRET must all be set")


# --- Who is it ---


class OnlyMe(GoogleTokenVerifier):
    """Accepts one verified Google address. Used on every request."""

    async def verify_token(self, token: str):
        access = await super().verify_token(token)
        if access is None:
            return None
        email = str(access.claims.get("email") or "").strip().lower()
        verified = str(access.claims.get("email_verified")).lower() == "true"
        if not verified or email != EMAIL:
            print("Refused a Google account that isn't CONNECTOR_EMAIL")
            return None
        return access


class SignIn(OAuthProxy):
    async def _extract_upstream_claims(self, idp_tokens: dict):
        # The library calls this just before it hands out access
        if await only_me.verify_token(idp_tokens.get("access_token", "")) is None:
            raise TokenError("invalid_grant", "This Google account can't use this connector.")
        return None


only_me = OnlyMe(
    required_scopes=["openid", EMAIL_SCOPE],
    audience=CLIENT_ID,  # only sign-ins made for this connector
    # Saves asking Google on every tap. A removed account works 5 more minutes.
    cache_ttl_seconds=300,
    max_cache_size=20,
)

auth = SignIn(
    upstream_authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
    upstream_token_endpoint="https://oauth2.googleapis.com/token",
    upstream_client_id=CLIENT_ID,
    upstream_client_secret=CLIENT_SECRET,
    token_verifier=only_me,
    base_url=PUBLIC_URL,
    allowed_client_redirect_uris=[CLAUDE_CALLBACK],
    enable_cimd=False,  # otherwise it would fetch web addresses callers send it
    # offline and consent: so Google lets the sign-in renew itself
    extra_authorize_params={"access_type": "offline", "prompt": "consent select_account"},
)

mcp = FastMCP("SmartScheduler", auth=auth)


# --- What it can do ---

ID = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


async def ask_app(method: str, path: str, **params) -> dict:
    params = {name: value for name, value in params.items() if value is not None}
    try:
        # Claude gives a widget 15 seconds, so answer before that
        async with httpx2.AsyncClient(base_url=APP_URL, timeout=13) as client:
            response = await client.request(method, path, params=params)
    except httpx2.TimeoutException:
        raise ToolError("That took too long. Refresh to see whether it worked.") from None
    except httpx2.HTTPError:
        raise ToolError("SmartScheduler isn't answering. Nothing was changed.") from None
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code != 200:
        # 400, 404 and 409 carry a sentence written for people. A 500 can hold
        # inner details, so those stay in the server's log.
        if response.status_code in (400, 404, 409) and isinstance(data.get("detail"), str):
            raise ToolError(data["detail"])
        print(f"The app answered {response.status_code} to {method} {path}")
        raise ToolError("SmartScheduler had a problem with that.")
    return data


READS = {"readOnlyHint": True, "openWorldHint": False}
CHANGES = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


@mcp.tool(annotations={"title": "Read today", **READS})
async def get_today() -> dict:
    """What is on now, the break if there is one, what is next, today's tasks, tasks for any time, and habits."""
    return await ask_app("GET", "/widget")


@mcp.tool(annotations={"title": "Finish a task", **CHANGES})
async def finish_task(task_id: Annotated[str, ID]) -> dict:
    """Mark exactly this task done. Safe to repeat. Returns an undo_id that works for an hour."""
    return await ask_app("POST", f"/tasks/{task_id}/done")


@mcp.tool(annotations={"title": "Finish a habit", **CHANGES})
async def finish_habit(
    habit_id: Annotated[str, ID],
    date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="The date from get_today")],
) -> dict:
    """Mark this habit done for that day. Safe to repeat. Returns an undo_id."""
    return await ask_app("POST", f"/habits/{habit_id}/done", date_str=date)


@mcp.tool(annotations={"title": "Start a task", **CHANGES})
async def start_task(
    task_id: Annotated[str, ID],
    minutes: Annotated[
        int | None, Field(ge=1, le=720, description="Leave out to use the time left or the estimate")
    ] = None,
) -> dict:
    """Start the timer on exactly this task. A running task is paused first, with its place saved. Safe to repeat. Returns an undo_id."""
    return await ask_app("POST", f"/tasks/{task_id}/start", minutes=minutes)


@mcp.tool(annotations={"title": "Take a break", **CHANGES})
async def take_break(
    task_id: Annotated[str, ID],
    minutes_left: Annotated[
        int | None, Field(ge=1, le=720, description="Time left on the task. Leave out to work it out from the clock")
    ] = None,
) -> dict:
    """Pause the running task and start a 15-minute break. During the break, repeat it with minutes_left to correct the time left. Returns an undo_id."""
    return await ask_app("POST", f"/tasks/{task_id}/break", left=minutes_left)


@mcp.tool(annotations={"title": "Add time", **CHANGES, "idempotentHint": False})
async def add_time(
    task_id: Annotated[str, ID],
    minutes: Annotated[int, Field(ge=1, le=240)],
) -> dict:
    """Add minutes to the running task, or to the break from it. Each call adds more. Returns an undo_id."""
    return await ask_app("POST", f"/tasks/{task_id}/more", minutes=minutes)


@mcp.tool(annotations={"title": "Stop for today", **CHANGES})
async def stop_task(task_id: Annotated[str, ID]) -> dict:
    """Stop the running or paused task for today, with its place saved. Safe to repeat. Returns an undo_id."""
    return await ask_app("POST", f"/tasks/{task_id}/stop")


@mcp.tool(annotations={"title": "Undo the last change", **CHANGES})
async def undo(undo_id: Annotated[str, ID]) -> dict:
    """Reverse the last Done, Start, break, added time or stop, up to an hour later."""
    return await ask_app("POST", f"/undo-done/{undo_id}")


# --- The front door ---


class FrontDoor:
    """Turns strangers away before the login library sees them."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return
        headers = dict(scope["headers"])
        path = scope["path"]
        # Fly's own proxy writes this header, and it is the only way in
        address = headers.get(b"fly-client-ip", b"").decode("latin-1")
        if path not in SIGN_IN_PAGES and not self.is_claude(address):
            print(f"Turned away {address or 'unknown'}: {scope['method']} {path[:80]!r}")
            return await self.refuse(send, 403, "This is private.")
        size = 0

        async def limited_receive():
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            # Counted as it arrives, since not every request says its length
            return message if size <= MAX_BODY else {"type": "http.disconnect"}

        await self.app(scope, limited_receive, send)

    @staticmethod
    def is_claude(address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in network for network in CLAUDE_SERVERS)

    @staticmethod
    async def refuse(send, status: int, words: str):
        body = json.dumps({"error": words}).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


app = FrontDoor(mcp.http_app(path="/mcp", stateless_http=True, json_response=True))
