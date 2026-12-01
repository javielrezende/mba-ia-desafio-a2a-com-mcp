"""Central de salas: MCP server over Streamable HTTP (revision 2026-07-28).

Three tools (`listar_salas`, `consultar_disponibilidade`, `reservar_sala`) and
one resource (`politica://uso`). Stateless + JSON responses: every request is
self-contained and carries its protocol version and client capabilities in
`params._meta` (the SDK rejects a request without them with -32602 / HTTP 400).

MRTR on `reservar_sala`: when the requested room is taken, the resolver
`escolha_de_sala` returns `Elicit(...)` and the SDK ends the call with an
`input_required` result (one form elicitation + a sealed `requestState`)
instead of calling the client back; the client retries with a new JSON-RPC id,
`inputResponses` and the echoed `requestState`. The server keeps nothing
between rounds: the resolver recomputes the alternatives from the arguments,
and `RequestStateSecurity` seals the state with AES-256-GCM under
`REQUEST_STATE_SECRET`, bound to method + tool + arguments digest, with an
expiry of `REQUEST_STATE_TTL_SECONDS`. A tampered or expired token, or retry
arguments that differ from the sealed ones, is rejected with -32602. A client
without the form elicitation capability gets -32021 (HTTP 400).

Run: python server.py
"""

from typing import Annotated, Any, Literal

import uvicorn
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field, create_model

import env
from domain import ERROR_NO_ALTERNATIVES, DomainError, Interval, RoomBook
from logging_middleware import RequestLogMiddleware

# --------------------------------------------------------------------------- #
# Server and domain state                                                      #
# --------------------------------------------------------------------------- #
book = RoomBook(env.DATA_DIR)

mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(
        keys=[env.REQUEST_STATE_SECRET],
        ttl=env.REQUEST_STATE_TTL_SECONDS,
    ),
)

ELICITATION_MESSAGE = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."
REASON_DECLINED = "recusado"
REASON_CANCELLED = "cancelado"


# --------------------------------------------------------------------------- #
# Output schemas (field names are contract, in Portuguese)                     #
# --------------------------------------------------------------------------- #
class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def _choice_schema(alternatives: list[str]) -> type[BaseModel]:
    """Flat elicitation schema: one string `sala` restricted to the alternatives.

    Two or more alternatives render as `enum`; a single one renders as `const`
    (pydantic's rendering of a one-value Literal, accepted by the challenge).
    """
    return create_model(
        "EscolhaDeSala",
        sala=(Literal[tuple(alternatives)], Field(title="Sala", description="Sala alternativa escolhida")),
    )


def _validated(sala: str, inicio: str, fim: str) -> Interval:
    try:
        return book.validate(sala, inicio, fim)
    except DomainError as exc:
        raise ToolError(str(exc)) from None


# --------------------------------------------------------------------------- #
# Resolver (MRTR)                                                              #
# --------------------------------------------------------------------------- #
async def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[Any] | None:
    """Ask for an alternative room only when the requested one is taken.

    Runs before the tool body on every round, from the arguments alone (no
    server memory). Returns None when there is nothing to ask: invalid request
    (the body reports the policy error) or a free room (the body books it).

    Raises:
        ToolError: Conflict with no alternative room (no elicitation is sent).
    """
    try:
        interval = book.validate(sala, inicio, fim)
    except DomainError:
        return None
    if not book.conflicts(sala, interval):
        return None
    alternatives = book.alternatives(sala, interval)
    if not alternatives:
        raise ToolError(ERROR_NO_ALTERNATIVES)
    return Elicit(ELICITATION_MESSAGE, _choice_schema(alternatives))


# --------------------------------------------------------------------------- #
# Tools                                                                        #
# --------------------------------------------------------------------------- #
@mcp.tool()
def listar_salas() -> ListaDeSalas:
    """Lista todas as salas com capacidade e recursos."""
    return ListaDeSalas(salas=[SalaOut(**room) for room in book.room_dicts()])


@mcp.tool()
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
    interval = _validated(sala, inicio, fim)
    conflicts = book.conflicts(sala, interval)
    return Disponibilidade(
        sala=sala,
        livre=not conflicts,
        conflitos=[ConflitoOut(id=r.id, inicio=r.inicio, fim=r.fim, responsavel=r.responsavel) for r in conflicts],
    )


@mcp.tool()
async def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[Any], Resolve(escolha_de_sala)],
) -> ReservaOut:
    """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
    interval = _validated(sala, inicio, fim)
    if isinstance(escolha, CancelledElicitation):
        return ReservaOut(reservado=False, motivo=REASON_CANCELLED)
    if not isinstance(escolha, AcceptedElicitation):
        return ReservaOut(reservado=False, motivo=REASON_DECLINED)
    # Accepted: `data` is None when nothing was asked (room free), else the validated choice.
    target = sala if escolha.data is None else escolha.data.sala
    if book.conflicts(target, interval):
        raise ToolError(ERROR_NO_ALTERNATIVES)
    reservation = book.book(target, interval, responsavel)
    return ReservaOut(
        reserva=reservation.id,
        sala=reservation.sala,
        inicio=reservation.inicio,
        fim=reservation.fim,
        responsavel=reservation.responsavel,
        politica=book.policy_version,
    )


# --------------------------------------------------------------------------- #
# Resource                                                                     #
# --------------------------------------------------------------------------- #
@mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    """Politica de uso das salas. A primeira linha declara a versao."""
    return book.policy_text


# --------------------------------------------------------------------------- #
# Entry point                                                                  #
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    app = mcp.streamable_http_app(
        streamable_http_path=env.MCP_PATH,
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=env.MCP_ALLOWED_HOSTS,
        ),
    )
    uvicorn.run(RequestLogMiddleware(app), host=env.MCP_HOST, port=env.MCP_PORT)
