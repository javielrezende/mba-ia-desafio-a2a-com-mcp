"""Room domain: starter JSON data, usage policy rules, conflicts and alternatives.

Deliberately small: rooms and the policy are read-only files from `dados/`,
reservations live in memory (seeded from `dados/reservas.json`) and are not
persisted across restarts. Every rule of the challenge lives here; the MCP
layer (server.py) only maps outcomes to the protocol.

Error messages are part of the contract and stay in Portuguese, exactly as the
challenge statement fixes them.
"""

import itertools
import json
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

# --------------------------------------------------------------------------- #
# Policy constants (dados/politica-de-uso.md)                                  #
# --------------------------------------------------------------------------- #
SAO_PAULO = timezone(timedelta(hours=-3))
WINDOW_START = time(8, 0)
WINDOW_END = time(20, 0)
MAX_DURATION = timedelta(hours=2)
MAX_ALTERNATIVES = 3

ERROR_UNKNOWN_ROOM = "Sala inexistente: {room}"
ERROR_OUTSIDE_WINDOW = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERROR_DURATION = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERROR_INTERVAL = "Intervalo invalido: fim deve ser posterior a inicio"
ERROR_BAD_DATETIME = "Intervalo invalido: inicio e fim devem ser datas ISO 8601"
ERROR_NO_ALTERNATIVES = "Sem alternativas disponiveis no intervalo"


class DomainError(Exception):
    """A business rule refused the request; the message is the contract text."""


@dataclass(frozen=True)
class Room:
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


@dataclass(frozen=True)
class Reservation:
    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str

    @property
    def start(self) -> datetime:
        return _parse(self.inicio)

    @property
    def end(self) -> datetime:
        return _parse(self.fim)


@dataclass(frozen=True)
class Interval:
    """A validated request interval: the original strings plus parsed datetimes."""

    inicio: str
    fim: str
    start: datetime
    end: datetime

    def overlaps(self, reservation: Reservation) -> bool:
        return self.start < reservation.end and reservation.start < self.end


def _parse(value: str) -> datetime:
    """Parse an ISO 8601 timestamp; a value without offset is taken as Sao Paulo time."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=SAO_PAULO)


def _inside_window(moment: datetime) -> bool:
    local = moment.astimezone(SAO_PAULO).time()
    return WINDOW_START <= local <= WINDOW_END


class RoomBook:
    """In-memory booking state for one process."""

    def __init__(self, data_dir: Path) -> None:
        rooms = json.loads((data_dir / "salas.json").read_text(encoding="utf-8"))
        reservations = json.loads((data_dir / "reservas.json").read_text(encoding="utf-8"))
        self.policy_text = (data_dir / "politica-de-uso.md").read_text(encoding="utf-8")
        self.policy_version = self.policy_text.splitlines()[0].split(":", 1)[1].strip()
        self.rooms: dict[str, Room] = {r["id"]: Room(**r) for r in rooms}
        self.reservations: list[Reservation] = [Reservation(**r) for r in reservations]
        next_number = max((int(r.id.rsplit("-", 1)[1]) for r in self.reservations), default=0) + 1
        self._ids = itertools.count(next_number)

    # ----------------------------------------------------------------------- #
    # Validation                                                               #
    # ----------------------------------------------------------------------- #
    def validate(self, sala: str, inicio: str, fim: str) -> Interval:
        """Apply the room and policy rules shared by availability and booking.

        Order: unknown room, inverted/empty interval, usage window, duration.

        Raises:
            DomainError: With the exact contract message of the first broken rule.
        """
        if sala not in self.rooms:
            raise DomainError(ERROR_UNKNOWN_ROOM.format(room=sala))
        try:
            start, end = _parse(inicio), _parse(fim)
        except ValueError:
            raise DomainError(ERROR_BAD_DATETIME) from None
        if end <= start:
            raise DomainError(ERROR_INTERVAL)
        same_day = start.astimezone(SAO_PAULO).date() == end.astimezone(SAO_PAULO).date()
        if not (same_day and _inside_window(start) and _inside_window(end)):
            raise DomainError(ERROR_OUTSIDE_WINDOW)
        if end - start > MAX_DURATION:
            raise DomainError(ERROR_DURATION)
        return Interval(inicio=inicio, fim=fim, start=start, end=end)

    # ----------------------------------------------------------------------- #
    # Queries                                                                  #
    # ----------------------------------------------------------------------- #
    def conflicts(self, sala: str, interval: Interval) -> list[Reservation]:
        return [r for r in self.reservations if r.sala == sala and interval.overlaps(r)]

    def alternatives(self, sala: str, interval: Interval) -> list[str]:
        """Free rooms with capacity >= the requested one, by capacity then id, at most three."""
        minimum = self.rooms[sala].capacidade
        candidates = [
            room
            for room in self.rooms.values()
            if room.id != sala and room.capacidade >= minimum and not self.conflicts(room.id, interval)
        ]
        candidates.sort(key=lambda room: (room.capacidade, room.id))
        return [room.id for room in candidates[:MAX_ALTERNATIVES]]

    # ----------------------------------------------------------------------- #
    # Commands                                                                 #
    # ----------------------------------------------------------------------- #
    def book(self, sala: str, interval: Interval, responsavel: str) -> Reservation:
        reservation = Reservation(
            id=f"res-{next(self._ids):04d}",
            sala=sala,
            inicio=interval.inicio,
            fim=interval.fim,
            responsavel=responsavel,
        )
        self.reservations.append(reservation)
        return reservation

    def room_dicts(self) -> list[dict]:
        return [asdict(room) for room in self.rooms.values()]
