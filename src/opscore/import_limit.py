"""Bound operational-import transport before JSON decoding."""

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from opscore.operational_import import MAX_IMPORT_BYTES

MAX_TRANSPORT_BYTES = 6 * MAX_IMPORT_BYTES + 65536


class OperationalImportLimit:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"].rstrip("/")
        if not (
            scope["method"] == "POST"
            and path.startswith("/api/incidents/")
            and path.endswith("/operational-import")
        ):
            await self.app(scope, receive, send)
            return
        rejected = JSONResponse({"detail": "Operational import too large"}, status_code=413)
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    size = int(value)
                except ValueError:
                    size = -1
                if size < 0 or size > MAX_TRANSPORT_BYTES:
                    await rejected(scope, receive, send)
                    return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_TRANSPORT_BYTES:
                await rejected(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)
