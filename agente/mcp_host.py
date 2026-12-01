"""MCP host side of the agent: one MCP client talking HTTP to the room server.

The agent translates protocol, never domain: it discovers the tools at runtime
(`tools/list`), reads the `politica://uso` resource, and drives the MRTR cycle
by hand. An `input_required` result is returned raw to the caller (the A2A
executor) instead of being answered by an elicitation callback, so the A2A Task
can pause. The `requestState` is treated as an opaque string: stored and echoed
byte for byte, never opened.

Every request carries the full `_meta` (protocol version, client info and the
`{"elicitation": {"form": {}}}` capability) and the mirrored headers
(`MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`): both are stamped by the
SDK's `ClientSession`. The caller's `traceparent` goes into `_meta` per request.

Run `python mcp_host.py` for a standalone MRTR round trip (no A2A involved).
"""

import asyncio
import re
import secrets
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from mcp import types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

import env

CLIENT_INFO = types.Implementation(name="agente-central-de-salas", version="1.0.0")
POLICY_URI = "politica://uso"
_POLICY_VERSION_LINE = re.compile(r"^\s*versao\s*:\s*(\S+)\s*$", re.IGNORECASE)
_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


# --------------------------------------------------------------------------- #
# Capability declaration                                                       #
# --------------------------------------------------------------------------- #
class FormOnlyElicitationSession(ClientSession):
    """`ClientSession` that declares elicitation in form mode only, with no callback.

    The SDK (mcp 2.3.0) only advertises elicitation when an elicitation callback
    is installed, and then advertises `{"form": {}, "url": {}}`; the per-call
    `_meta` cannot override it because the session stamp writes
    `io.modelcontextprotocol/clientCapabilities` last. The challenge requires
    exactly `{"elicitation": {"form": {}}}` and no callback (the agent must see
    the raw `input_required`), so this override is the smallest change.
    """

    def _build_capabilities(self, version: str) -> types.ClientCapabilities:
        capabilities = super()._build_capabilities(version)
        return capabilities.model_copy(
            update={"elicitation": types.ElicitationCapability(form=types.FormElicitationCapability())}
        )


# --------------------------------------------------------------------------- #
# Trace context                                                                #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TraceContext:
    """W3C trace context of one A2A Task: same trace-id, new span-id per MCP request."""

    trace_id: str
    flags: str = "01"

    @classmethod
    def from_header(cls, value: str | None) -> "TraceContext | None":
        """Parse an incoming `traceparent` header; None when absent or malformed."""
        match = _TRACEPARENT.match((value or "").strip().lower())
        if not match or match.group(2) == "0" * 32:
            return None
        return cls(trace_id=match.group(2), flags=match.group(4))

    @classmethod
    def new(cls) -> "TraceContext":
        return cls(trace_id=secrets.token_hex(16))

    def child_traceparent(self) -> str:
        return f"00-{self.trace_id}-{secrets.token_hex(8)}-{self.flags}"


# --------------------------------------------------------------------------- #
# Outcomes handed to the A2A side                                              #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ToolCompleted:
    """`resultType: complete` without `isError`."""

    structured: dict[str, Any]
    text: str


@dataclass(frozen=True)
class ToolFailed:
    """`isError: true`: `message` is the tool's own text, unchanged."""

    message: str


@dataclass(frozen=True)
class ToolInputRequired:
    """`resultType: input_required` with one form elicitation.

    `key` is the server-assigned `inputRequests` key, `field` the single
    property of the flat `requestedSchema`, `options` its `enum` (or `const`)
    in the server's order, and `request_state` the opaque token to echo.
    """

    key: str
    field: str
    options: tuple[str, ...]
    request_state: str


ToolOutcome = ToolCompleted | ToolFailed | ToolInputRequired


class McpHostError(Exception):
    """Protocol-level failure (JSON-RPC error or an unexpected result shape)."""


# --------------------------------------------------------------------------- #
# Host                                                                         #
# --------------------------------------------------------------------------- #
class McpHost:
    """A long-lived MCP client. Holding it open is not a session: every request
    carries its own `_meta`, and the server infers nothing from earlier ones."""

    def __init__(self, url: str = env.MCP_URL) -> None:
        self._url = url
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._negotiate_lock = asyncio.Lock()

    async def __aenter__(self) -> "McpHost":
        # Entering the transport and the session sends nothing over the wire:
        # the agent can start before the MCP server is up.
        async with AsyncExitStack() as stack:
            read, write = await stack.enter_async_context(streamable_http_client(self._url))
            self._session = await stack.enter_async_context(
                FormOnlyElicitationSession(
                    read,
                    write,
                    client_info=CLIENT_INFO,
                    read_timeout_seconds=env.MCP_TIMEOUT_SECONDS,
                )
            )
            self._stack = stack.pop_all()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        if self._stack is not None:
            await self._stack.__aexit__(*exc_info)
        self._stack = self._session = None

    async def _ready(self) -> ClientSession:
        """Negotiate the protocol version once (`server/discover`), lazily."""
        assert self._session is not None, "McpHost used outside its context"
        async with self._negotiate_lock:
            if self._session.protocol_version is None:
                try:
                    await self._session.discover()
                except MCPError as error:
                    raise McpHostError(f"Servidor MCP indisponivel: {error.error.message}") from error
        return self._session

    # ----------------------------------------------------------------------- #
    # Discovery                                                               #
    # ----------------------------------------------------------------------- #
    async def discover_tool(self, name: str, trace: TraceContext) -> types.Tool:
        """`tools/list` (all pages) and return the named tool; fails if it is not offered."""
        session = await self._ready()
        cursor: str | None = None
        try:
            while True:
                params = types.PaginatedRequestParams(cursor=cursor, _meta={"traceparent": trace.child_traceparent()})
                listing = await session.list_tools(params=params)
                for tool in listing.tools:
                    if tool.name == name:
                        return tool
                cursor = listing.next_cursor
                if not cursor:
                    break
        except MCPError as error:
            raise McpHostError(error.error.message) from error
        raise McpHostError(f"Tool indisponivel no servidor MCP: {name}")

    async def read_policy_version(self, trace: TraceContext) -> str:
        """`resources/read politica://uso` and extract the version from its first line."""
        session = await self._ready()
        try:
            result = await session.read_resource(POLICY_URI, meta={"traceparent": trace.child_traceparent()})
        except MCPError as error:
            raise McpHostError(error.error.message) from error
        text = next((c.text for c in result.contents if isinstance(c, types.TextResourceContents)), "")
        first_line = text.splitlines()[0] if text else ""
        match = _POLICY_VERSION_LINE.match(first_line)
        if not match:
            raise McpHostError(f"Versao da politica ausente na primeira linha de {POLICY_URI}")
        return match.group(1)

    # ----------------------------------------------------------------------- #
    # tools/call and the MRTR retry                                           #
    # ----------------------------------------------------------------------- #
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        trace: TraceContext,
        *,
        input_responses: types.InputResponses | None = None,
        request_state: str | None = None,
    ) -> ToolOutcome:
        """One `tools/call`. The SDK assigns a fresh JSON-RPC id to every send,
        so the MRTR retry never reuses the id of the original request."""
        session = await self._ready()
        try:
            result = await session.call_tool(
                name,
                arguments,
                input_responses=input_responses,
                request_state=request_state,
                meta={"traceparent": trace.child_traceparent()},
                allow_input_required=True,
            )
        except MCPError as error:
            raise McpHostError(error.error.message) from error
        if isinstance(result, types.InputRequiredResult):
            return _input_required(result)
        if not isinstance(result, types.CallToolResult):
            raise McpHostError(f"Resultado inesperado de {name}")
        text = " ".join(c.text for c in result.content if isinstance(c, types.TextContent))
        if result.is_error:
            return ToolFailed(message=text)
        return ToolCompleted(structured=dict(result.structured_content or {}), text=text)

    async def answer_choice(
        self,
        name: str,
        arguments: dict[str, Any],
        pending: ToolInputRequired,
        choice: str | None,
        trace: TraceContext,
    ) -> ToolOutcome:
        """Retry the original call answering the elicitation: `accept` with the
        chosen option, or `decline` when `choice` is None. The key and the
        `requestState` go back exactly as they came."""
        if choice is None:
            response = types.ElicitResult(action="decline")
        else:
            response = types.ElicitResult(action="accept", content={pending.field: choice})
        return await self.call_tool(
            name,
            arguments,
            trace,
            input_responses={pending.key: response},
            request_state=pending.request_state,
        )


def _input_required(result: types.InputRequiredResult) -> ToolInputRequired:
    """Read the single form elicitation out of an `input_required` result."""
    requests = result.input_requests or {}
    if len(requests) != 1 or not result.request_state:
        raise McpHostError("input_required sem exatamente um inputRequest e um requestState")
    key, request = next(iter(requests.items()))
    if not isinstance(request, types.ElicitRequest) or not isinstance(request.params, types.ElicitRequestFormParams):
        raise McpHostError("input_required com pedido diferente de elicitation em form mode")
    schema = request.params.requested_schema
    properties: dict[str, Any] = dict(schema.get("properties") or {})
    if len(properties) != 1:
        raise McpHostError("requestedSchema da elicitation deveria ter uma unica propriedade")
    field, spec = next(iter(properties.items()))
    options = tuple(spec["enum"]) if "enum" in spec else ((spec["const"],) if "const" in spec else ())
    if not options:
        raise McpHostError("requestedSchema da elicitation sem enum nem const")
    return ToolInputRequired(key=key, field=field, options=options, request_state=result.request_state)


# --------------------------------------------------------------------------- #
# Standalone MRTR round trip (Phase 4 check, no A2A)                           #
# --------------------------------------------------------------------------- #
async def _demo(choice: str | None) -> None:
    trace = TraceContext.new()
    arguments = {
        "sala": "sala-garagem",
        "inicio": "2026-11-03T14:00:00-03:00",
        "fim": "2026-11-03T15:00:00-03:00",
        "responsavel": "Marty",
    }
    async with McpHost() as host:
        tool = await host.discover_tool("reservar_sala", trace)
        print(f"trace-id {trace.trace_id}; tool {tool.name} required={tool.input_schema.get('required')}")
        print(f"politica {await host.read_policy_version(trace)}")
        outcome = await host.call_tool(tool.name, arguments, trace)
        print(f"first call -> {type(outcome).__name__}")
        if isinstance(outcome, ToolInputRequired):
            print(f"options {list(outcome.options)} key {outcome.key}")
            picked = None if choice == "recusar" else (choice or outcome.options[0])
            outcome = await host.answer_choice(tool.name, arguments, outcome, picked, trace)
            print(f"retry -> {type(outcome).__name__}")
        print(outcome)


if __name__ == "__main__":
    asyncio.run(_demo(sys.argv[1] if len(sys.argv) > 1 else None))
