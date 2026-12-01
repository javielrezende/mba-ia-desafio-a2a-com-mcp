"""A2A v1.0 server of the room booking agent (JSON-RPC binding, no streaming).

    GET  /.well-known/agent-card.json   Agent Card (v1.0 shape)
    POST /a2a                           SendMessage / GetTask (JSON-RPC 2.0)
    GET  /health                        liveness

Tasks live in the a2a-sdk `InMemoryTaskStore`; the paused MCP state of each
Task lives in `BookingExecutor`. The MCP client is opened with the app and
closed with it.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.context import ServerCallContext
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import env
from executor import BookingExecutor
from mcp_host import McpHost

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

# --------------------------------------------------------------------------- #
# Agent Card                                                                   #
# --------------------------------------------------------------------------- #
TEXT = "text/plain"

AGENT_CARD = AgentCard(
    name="Central de Salas",
    description="Reserva salas de reuniao da Hill Valley Tech.",
    provider=AgentProvider(organization="Hill Valley Tech", url="https://hillvalley.example"),
    version="1.0.0",
    supported_interfaces=[
        AgentInterface(url=f"{env.AGENT_PUBLIC_URL}{env.A2A_PATH}", protocol_binding="JSONRPC", protocol_version="1.0")
    ],
    capabilities=AgentCapabilities(streaming=False, push_notifications=False, extended_agent_card=False),
    default_input_modes=[TEXT],
    default_output_modes=[TEXT],
    skills=[
        AgentSkill(
            id="reservar-sala",
            name="Reservar sala",
            description="Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            tags=["salas", "agenda"],
            input_modes=[TEXT],
            output_modes=[TEXT],
            examples=[
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        )
    ],
)

# --------------------------------------------------------------------------- #
# A2A-Version default                                                          #
# --------------------------------------------------------------------------- #
class A2AVersionDefaultContextBuilder(DefaultServerCallContextBuilder):
    """Read a missing `A2A-Version` header as 1.0 instead of the SDK's 0.3.

    a2a-sdk 1.4.0 follows the spec rule "no header means 0.3" and answers
    -32009 to every request without it (`a2a/utils/version_validator.py`).
    The challenge's clients (validator, `exemplos/wire/08`) send v1.0 methods
    (`SendMessage`, `GetTask`, which do not exist in 0.3) without the header.
    An explicit header is kept as sent, so `A2A-Version: 0.3` is still refused.
    """

    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        context.state.setdefault("headers", {}).setdefault("a2a-version", "1.0")
        return context


# --------------------------------------------------------------------------- #
# Wiring                                                                       #
# --------------------------------------------------------------------------- #
mcp_host = McpHost(env.MCP_URL)
request_handler = DefaultRequestHandler(
    agent_executor=BookingExecutor(mcp_host),
    task_store=InMemoryTaskStore(),
    agent_card=AGENT_CARD,
)


@asynccontextmanager
async def lifespan(_app: Starlette) -> AsyncIterator[None]:
    async with mcp_host:
        yield


async def health(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


app = Starlette(
    lifespan=lifespan,
    routes=[
        *create_agent_card_routes(AGENT_CARD),
        *create_jsonrpc_routes(request_handler, env.A2A_PATH, context_builder=A2AVersionDefaultContextBuilder()),
        Route("/health", health),
    ],
)

if __name__ == "__main__":
    uvicorn.run(app, host=env.AGENT_HOST, port=env.AGENT_PORT)
