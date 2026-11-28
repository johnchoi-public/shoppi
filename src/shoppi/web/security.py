"""What has to happen around a request rather than inside a route.

- `Gate` (ASGI middleware): caps the size of every request body *before* it is
  read, checks the CSRF header, requires a session before an upload is accepted,
  and adds the security headers to every response. It is a plain ASGI middleware
  with nothing wrapped around the request stream: Starlette's function
  middlewares relay the body through a task group, which would hide the "too
  large" error raised mid-stream inside an ExceptionGroup.
- `RateLimiter`: small in-memory attempt counters for sign-in and the public
  endpoints.

Why a middleware and not checks in the routes: FastAPI reads and parses a
request body (JSON or a multipart upload, spooled to disk) before it runs the
route's dependencies, so by the time a route could say "not signed in" or "too
large", the bytes have already been taken.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import threading
import time
from collections import deque

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from shoppi.core.commands import AppError

KB, MB = 1024, 1024 * 1024
MAX_UPLOAD_BYTES = 20 * MB
MAX_WEBHOOK_BYTES = 2 * MB
MAX_JSON_BYTES = 4 * MB
MAX_SMALL_BYTES = 64 * KB

UPLOAD_PATHS = frozenset({"/api/documents/upload", "/api/catalog/upload", "/api/calls/upload"})
_WEBHOOK = re.compile(r"^/api/integrations/[^/]+/webhook/[^/]+$")


def body_limit(path: str) -> int:
    """The largest request body this path accepts."""
    if path in UPLOAD_PATHS:
        return MAX_UPLOAD_BYTES + MB  # the file, plus the form fields and multipart framing around it
    if _WEBHOOK.match(path):
        return MAX_WEBHOOK_BYTES
    if path.startswith(("/api/q/", "/api/cmd/")):
        return MAX_JSON_BYTES
    return MAX_SMALL_BYTES  # sign-in, the public intake form, chat messages, and anything else


class TooMany(AppError):
    status, code = 429, "rate_limited"


class BodyTooLarge(HTTPException):
    """Raised from inside the body stream. An HTTPException because FastAPI lets those
    through while it is parsing a body and turns anything else into a 400."""

    def __init__(self):
        super().__init__(status_code=413, detail="The request is too large.")


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def security_headers(*, frame_ancestors: str, https: bool) -> dict[str, str]:
    csp = "; ".join([
        "default-src 'self'",
        "script-src 'self'",
        # Styles only: components set a few inline styles (colours, grid positions).
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        f"frame-ancestors {frame_ancestors}",
    ])
    headers = {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        # Invite and intake links carry their token in the path: never pass a URL on.
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        "Cross-Origin-Opener-Policy": "same-origin",
    }
    # The older header browsers also honour; it can only say "nobody" or "same site".
    if frame_ancestors.strip() == "'none'":
        headers["X-Frame-Options"] = "DENY"
    elif frame_ancestors.strip() == "'self'":
        headers["X-Frame-Options"] = "SAMEORIGIN"
    if https:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    return headers


class Gate:
    """See the module docstring. `authenticate(request)` raises AppError if the request
    carries no valid session; it is only called for upload paths, and only gets the
    request's headers and cookies to look at (the body has not been read)."""

    def __init__(self, app: ASGIApp, *, headers: dict[str, str], authenticate):
        self.app = app
        self.headers = headers
        self.authenticate = authenticate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope["path"]
        request_headers = Headers(scope=scope)
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                out = MutableHeaders(raw=message.setdefault("headers", []))
                for name, value in self.headers.items():
                    out.setdefault(name, value)
                if path.startswith("/api/"):  # answers are per user and often personal data: never cache them
                    out.setdefault("Cache-Control", "no-store")
            await send(message)

        async def reject(response: JSONResponse) -> None:
            await response(scope, receive, send_with_headers)

        limit = body_limit(path)
        declared = request_headers.get("content-length")
        if declared is not None:
            if not declared.isdigit():
                return await reject(error_response(400, "invalid", "Bad Content-Length header."))
            if int(declared) > limit:
                return await reject(error_response(413, "too_large", "The request is too large."))

        writes = scope["method"] not in ("GET", "HEAD", "OPTIONS")
        # Every state-changing API call must carry a header a cross-site form can't set.
        # Webhooks are exempt: they come from other servers and are signed instead.
        if writes and path.startswith("/api/") and not _WEBHOOK.match(path) and request_headers.get("x-requested-with") != "shoppi":
            return await reject(error_response(403, "csrf", "Missing X-Requested-With header."))

        if writes and path in UPLOAD_PATHS:
            # Uploads are the big bodies: nothing is read from someone who isn't signed in.
            try:
                await run_in_threadpool(self.authenticate, Request(scope))
            except AppError as e:
                return await reject(error_response(e.status, e.code, e.message))

        received = 0

        async def limited_receive() -> Message:
            # Content-Length can be absent (chunked) or wrong, so count what actually arrives.
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge()
            return message

        try:
            await self.app(scope, limited_receive, send_with_headers)
        except BodyTooLarge:
            if started:
                raise
            await reject(error_response(413, "too_large", "The request is too large."))
        except Exception:
            # An unexpected failure still gets an answer in the API's shape, with the
            # security headers. Re-raised so the server logs it as it always did.
            if not started:
                try:
                    await reject(error_response(500, "server_error", "Something went wrong on the server."))
                except Exception:  # the client has gone: the original failure is the one worth reporting
                    pass
            raise


# ---- Rate limiting ----------------------------------------------------------------


def key_part(value: str) -> str:
    """A fixed-size stand-in for caller-supplied text (an email address) in a limiter key."""
    return hashlib.sha256(value.strip().lower().encode()).hexdigest()[:24]


def client_key(host: str | None) -> str:
    """The client address as a limiter key. An IPv6 client is counted by its /64:
    one subscriber normally holds a whole /64, so counting single addresses would
    give them 2**64 separate allowances."""
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return "unknown"
    if address.version == 6:
        mapped = address.ipv4_mapped
        if mapped is not None:
            return str(mapped)
        return str(ipaddress.ip_network((address, 64), strict=False).network_address) + "/64"
    return str(address)


class RateLimiter:
    """Sliding-window attempt counters, per process.

    Memory is bounded: keys are short (caller-supplied text goes through
    `key_part`), idle keys are swept out, and past `max_keys` the least recently
    used are dropped. One worker only: several workers need a shared limiter at
    the proxy (see the README's deployment notes).
    """

    def __init__(self, max_keys: int = 50_000):
        self._hits: dict[str, tuple[int, deque[float]]] = {}
        self._lock = threading.Lock()
        self._max_keys = max_keys
        self._swept = time.monotonic()

    def _live(self, key: str, window_s: int, now: float) -> deque[float] | None:
        entry = self._hits.get(key)
        if entry is None:
            return None
        hits = entry[1]
        while hits and now - hits[0] > window_s:
            hits.popleft()
        if not hits:
            del self._hits[key]
            return None
        return hits

    def _record(self, key: str, window_s: int, now: float) -> None:
        entry = self._hits.get(key)
        if entry is None:
            entry = self._hits[key] = (window_s, deque())
        entry[1].append(now)
        if len(self._hits) > self._max_keys or now - self._swept > 60:
            self._sweep(now)

    def _sweep(self, now: float) -> None:
        self._swept = now
        for key in [k for k, (window_s, hits) in self._hits.items() if not hits or now - hits[-1] > window_s]:
            del self._hits[key]
        if len(self._hits) > self._max_keys:  # still too many live keys: drop the least recently used
            oldest = sorted(self._hits, key=lambda k: self._hits[k][1][-1])
            for key in oldest[: len(self._hits) - self._max_keys + self._max_keys // 10]:
                del self._hits[key]

    def check(self, key: str, limit: int, window_s: int) -> None:
        """Count one attempt against `key`; raise TooMany if that is more than `limit` per window."""
        now = time.monotonic()
        with self._lock:
            hits = self._live(key, window_s, now)
            if hits is not None and len(hits) >= limit:
                raise TooMany("Too many attempts. Please wait a few minutes and try again.")
            self._record(key, window_s, now)

    def blocked(self, key: str, limit: int, window_s: int) -> bool:
        """Has `key` already used up its attempts? Doesn't count as one."""
        with self._lock:
            hits = self._live(key, window_s, time.monotonic())
            return hits is not None and len(hits) >= limit

    def require(self, key: str, limit: int, window_s: int) -> None:
        if self.blocked(key, limit, window_s):
            raise TooMany("Too many attempts. Please wait a few minutes and try again.")

    def hit(self, key: str, window_s: int) -> None:
        """Count one attempt (a failure) without checking."""
        with self._lock:
            self._record(key, window_s, time.monotonic())

    def forgive(self, key: str) -> None:
        """Take back the most recent attempt counted against `key` (it turned out to be legitimate)."""
        with self._lock:
            entry = self._hits.get(key)
            if entry and entry[1]:
                entry[1].pop()
                if not entry[1]:
                    del self._hits[key]

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def __len__(self) -> int:
        return len(self._hits)
