"""Parsing of the two fixed text formats the agent accepts (no natural language).

    reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>
    escolha=<id da sala> | escolha=recusar

Only the shape is checked here. Whether a room exists, whether the dates are
valid or inside the policy is the MCP server's decision, never the agent's.
"""

import re
from dataclasses import dataclass

BOOKING_FIELDS = ("sala", "inicio", "fim", "responsavel")
DECLINE = "recusar"
USAGE = "Pedido invalido: use reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"

_BOOKING = re.compile(
    r"^reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>\S.*?)\s*$"
)
_CHOICE = re.compile(r"^escolha=(?P<valor>\S+)\s*$")


@dataclass(frozen=True)
class Choice:
    """Answer to a paused Task: a room id, or None when the user declined."""

    room: str | None

    @property
    def declined(self) -> bool:
        return self.room is None


def parse_booking(text: str) -> dict[str, str] | None:
    """Return the `reservar_sala` arguments, or None when the text is not a booking request."""
    match = _BOOKING.match(text.strip())
    return {field: match.group(field) for field in BOOKING_FIELDS} if match else None


def parse_choice(text: str) -> Choice | None:
    """Return the choice, or None when the text is not `escolha=<valor>`."""
    match = _CHOICE.match(text.strip())
    if not match:
        return None
    value = match.group("valor")
    return Choice(room=None if value == DECLINE else value)
