from __future__ import annotations

from app.bindguard import is_allowed_origin, is_allowed_request_host


class HostOriginGuardMiddleware:
    """Reject requests whose Host is not loopback, and cross-origin writes.

    Pure ASGI so it adds no dependency and sees every request before routing.
    Host is checked on every method (the DNS-rebinding defense); Origin is
    checked only on state-changing methods, where a hostile page could
    otherwise drive the unauthenticated local API (CSRF). Rejections are a
    plain 400 with no CORS headers, so a cross-origin caller cannot read them.
    """

    _WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers", [])}
            host = headers.get("host")
            if not is_allowed_request_host(host):
                await self._reject(send, "host")
                return
            if scope.get("method", "").upper() in self._WRITE_METHODS:
                if not is_allowed_origin(headers.get("origin")):
                    await self._reject(send, "origin")
                    return
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send, reason: str) -> None:
        body = (
            '{"detail":"request rejected by host/origin guard"}'
            if reason
            else "{}"
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
