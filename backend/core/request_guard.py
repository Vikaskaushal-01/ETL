"""
ASGI middleware run on every request after authentication: rate limiting (429 with Retry-After),
Prometheus request metrics and the audit trail.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime

from backend.core import audit, metrics, ratelimit

logger = logging.getLogger("etl_request_guard")

PUBLIC_PREFIXES = ("/api/v1/auth/", "/api/v1/health")


def _client_ip(scope: dict, headers: dict) -> str:
    if os.getenv("TRUST_PROXY", "false").strip().lower() in ("1", "true", "yes", "on"):
        forwarded = headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()[:64]
    client = scope.get("client")
    return (client[0] if client else "unknown")[:64]


def _session_email(headers: dict):
    from backend.core.security import verify_token
    auth = headers.get("authorization", "")
    return verify_token(auth[7:].strip()) if auth.lower().startswith("bearer ") else None


def _route_label(scope: dict, path: str, status: int) -> str:
    """A bounded label: the matched route template, else a coarse bucket (ids never become labels)."""
    route = scope.get("route")
    template = getattr(route, "path", None)
    if template and template != "/" and not template.startswith("/static"):
        if path.startswith("/api/v1/") and not template.startswith("/api/"):
            template = "/api/v1" + template  # routes of included routers carry their path without the prefix
        return template
    if path.startswith("/api/"):
        return "unmatched" if status == 404 else audit.describe("GET", path)[0][4:]
    if path == "/":
        return "/"
    return "/static" if path.startswith("/static") else "static"


class RequestGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path, method = scope.get("path", ""), scope.get("method", "GET")
        if path == "/metrics":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        public = path.startswith(PUBLIC_PREFIXES)
        if public:
            # /auth/* routes check the session themselves; a client-sent X-User-Email is never trusted here
            identity = _session_email(headers)
            auth_method = "session" if identity else "anonymous"
        else:
            # on protected routes the auth middleware replaced X-User-Email with the verified account
            identity = headers.get("x-user-email")
            auth_method = headers.get("x-auth-method", "session") if identity else "anonymous"
        ip = _client_ip(scope, headers)

        limit = ratelimit.check(path, identity, ip)
        extra_headers = []
        if limit is not None:
            allowed, cap, remaining, retry = limit
            extra_headers = [(b"x-ratelimit-limit", str(cap).encode()), (b"x-ratelimit-remaining", str(remaining).encode())]
            if not allowed:
                retry_after = max(1, int(retry + 0.999))
                body = json.dumps({"detail": f"Too many requests. Try again in {retry_after} s."}).encode()
                await send({"type": "http.response.start", "status": 429, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                    (b"retry-after", str(retry_after).encode()), *extra_headers]})
                await send({"type": "http.response.body", "body": body})
                metrics.request_started()
                metrics.request_finished(method, _route_label(scope, path, 429), 429, 0.0)
                if audit.should_audit(method, path):
                    self._audit(scope, method, path, 429, identity, auth_method, ip, headers, 0.0)
                return

        status_holder = {"status": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                if extra_headers:
                    message = {**message, "headers": list(message.get("headers", [])) + extra_headers}
            await send(message)

        started = time.perf_counter()
        metrics.request_started()
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed = time.perf_counter() - started
            status = status_holder["status"]
            metrics.request_finished(method, _route_label(scope, path, status), status, elapsed)
            if audit.should_audit(method, path):
                self._audit(scope, method, path, status, identity, auth_method, ip, headers, elapsed)

    @staticmethod
    def _audit(scope, method, path, status, identity, auth_method, ip, headers, elapsed):
        try:
            route = getattr(scope.get("route"), "path", None)
            action, resource = audit.describe(method, path, route)
            audit.record({
                "created_at": datetime.utcnow(), "actor": identity, "auth_method": auth_method, "action": action,
                "method": method, "path": path[:500], "resource": resource, "status_code": status, "ip": ip,
                "user_agent": headers.get("user-agent", "")[:255], "duration_ms": int(elapsed * 1000),
            })
        except Exception as e:  # auditing never breaks a request
            logger.warning(f"Audit entry not recorded: {e}")
