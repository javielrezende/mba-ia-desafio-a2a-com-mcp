"""ASGI middleware that logs every JSON-RPC request to stderr.

It sits in front of the MCP transport, so even requests the SDK rejects
(missing `_meta`, header mismatch) are logged. One line per request with the
JSON-RPC method, id, `Mcp-Name`/tool name and the `traceparent` found in
`params._meta`, plus one line with the HTTP status of the answer.
"""

import json
import logging
import sys

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("mcp.requests")
_handler = logging.StreamHandler(sys.stderr)
_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
logger.addHandler(_handler)
logger.setLevel(logging.INFO)
logger.propagate = False


def _describe(body: bytes) -> str:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return "method=? id=? (unparseable body)"
    if not isinstance(payload, dict):
        return "method=? id=? (not a JSON-RPC object)"
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    target = params.get("name") or params.get("uri") or "-"
    retry = " retry=true" if "requestState" in params else ""
    return (
        f"method={payload.get('method')} id={json.dumps(payload.get('id'))} "
        f"target={target}{retry} traceparent={meta.get('traceparent', '-')}"
    )


class RequestLogMiddleware:
    """Log method, id and traceparent of each POST before handing it to the app."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        summary = _describe(body)
        logger.info("mcp request  %s", summary)

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def send_logged(message: Message) -> None:
            if message["type"] == "http.response.start":
                logger.info("mcp response http=%s %s", message["status"], summary)
            await send(message)

        await self.app(scope, replay, send_logged)
