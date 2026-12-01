"""A2A side of the agent: the Task state machine and THE BRIDGE to MCP.

    SendMessage (no taskId)  -> SUBMITTED -> WORKING -> tools/list, resources/read, tools/call
        complete             -> COMPLETED with the `reserva` artifact
        isError              -> FAILED with the tool's own message
        input_required       -> INPUT_REQUIRED "alternativas: a, b"  (requestState kept here)
    SendMessage (taskId, "escolha=...") on a paused Task
        option in the enum   -> WORKING -> tools/call retry (new id, same key, same requestState)
        escolha=recusar      -> retry with action=decline -> CANCELED
        anything else        -> stays INPUT_REQUIRED, same list repeated

Terminal Tasks are final: the a2a-sdk request handler refuses any message that
names a COMPLETED, CANCELED or FAILED Task before it reaches this executor.

The agent holds no room rules: conflicts, policy and alternatives come from
the MCP server. The only thing checked here is the elicitation's own schema
(is the answer one of the offered options?), which is protocol, not domain.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Part, Task, TaskState, TaskStatus

from mcp_host import McpHost, McpHostError, ToolCompleted, ToolFailed, ToolInputRequired, ToolOutcome, TraceContext
from parsing import BOOKING_FIELDS, USAGE, parse_booking, parse_choice

logger = logging.getLogger("agente")

BOOKING_TOOL = "reservar_sala"
ARTIFACT_NAME = "reserva"
ARTIFACT_FIELDS = ("reserva", "sala", "inicio", "fim", "responsavel")
INTERNAL_ERROR = "Erro interno do agente"


# --------------------------------------------------------------------------- #
# Per-Task paused state                                                        #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PausedTask:
    """Everything needed to resume one paused Task. Never leaves the process:
    the `requestState` inside `pending` is not written to any A2A payload."""

    tool: str
    arguments: dict[str, Any]
    pending: ToolInputRequired
    policy: str
    trace: TraceContext


def alternatives_line(pending: ToolInputRequired) -> str:
    """The exact pause message: options in the elicitation's enum order."""
    return "alternativas: " + ", ".join(pending.options)


# --------------------------------------------------------------------------- #
# Executor                                                                     #
# --------------------------------------------------------------------------- #
class BookingExecutor(AgentExecutor):
    """Bridges one A2A Task to the MCP `reservar_sala` call and its MRTR retry."""

    def __init__(self, host: McpHost) -> None:
        self._host = host
        # task_id -> paused state. The a2a-sdk runs one execute() at a time per
        # Task, so two paused Tasks never share or swap a requestState.
        self._paused: dict[str, PausedTask] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id = context.task_id or "", context.context_id or ""
        updater = TaskUpdater(event_queue, task_id, context_id)
        text = context.get_user_input()
        headers = (context.call_context.state.get("headers") if context.call_context else None) or {}
        trace = TraceContext.from_header(headers.get("traceparent"))
        try:
            paused = self._paused.get(task_id)
            if paused is None:
                if context.current_task is None:
                    # A new Task is published first, in SUBMITTED, carrying the user's message.
                    history = [context.message] if context.message else []
                    await event_queue.enqueue_event(
                        Task(
                            id=task_id,
                            context_id=context_id,
                            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                            history=history,
                        )
                    )
                await self._start(updater, text, trace or TraceContext.new())
            else:
                await self._resume(updater, paused, text, trace or paused.trace)
        except McpHostError as error:
            self._paused.pop(task_id, None)
            logger.warning("task=%s mcp error: %s", task_id, error)
            await updater.failed(self._message(updater, str(error)))
        except Exception:
            self._paused.pop(task_id, None)
            logger.exception("task=%s unexpected failure", task_id)
            await updater.failed(self._message(updater, INTERNAL_ERROR))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """CancelTask: drop the paused state (the MCP server holds none to clean)."""
        self._paused.pop(context.task_id or "", None)
        await TaskUpdater(event_queue, context.task_id or "", context.context_id or "").cancel()

    # ----------------------------------------------------------------------- #
    # New Task                                                                #
    # ----------------------------------------------------------------------- #
    async def _start(self, updater: TaskUpdater, text: str, trace: TraceContext) -> None:
        await updater.start_work()
        arguments = parse_booking(text)
        if arguments is None:
            await updater.failed(self._message(updater, USAGE))
            return

        # Runtime discovery: the tool must be offered and its required inputs
        # must be ones this request carries. Nothing about tools is hardcoded
        # beyond the name the skill maps to.
        tool = await self._host.discover_tool(BOOKING_TOOL, trace)
        missing = set(tool.input_schema.get("required") or ()) - set(BOOKING_FIELDS)
        if missing:
            raise McpHostError(f"{tool.name} exige campos que o pedido nao traz: {', '.join(sorted(missing))}")
        policy = await self._host.read_policy_version(trace)

        logger.info("task=%s tools/call %s trace=%s", updater.task_id, tool.name, trace.trace_id)
        outcome = await self._host.call_tool(tool.name, arguments, trace)
        await self._settle(updater, outcome, tool.name, arguments, policy, trace)

    # ----------------------------------------------------------------------- #
    # Continuation of a paused Task                                           #
    # ----------------------------------------------------------------------- #
    async def _resume(self, updater: TaskUpdater, paused: PausedTask, text: str, trace: TraceContext) -> None:
        choice = parse_choice(text)
        if choice is None or (not choice.declined and choice.room not in paused.pending.options):
            # Not one of the offered options: stay paused and repeat the list.
            await updater.requires_input(self._message(updater, alternatives_line(paused.pending)))
            return

        await updater.start_work()
        del self._paused[updater.task_id]
        # THE BRIDGE, way back: the stored requestState and inputRequests key
        # return to the MCP server unchanged, in a new tools/call (new id).
        logger.info("task=%s tools/call %s retry trace=%s", updater.task_id, paused.tool, trace.trace_id)
        outcome = await self._host.answer_choice(paused.tool, paused.arguments, paused.pending, choice.room, trace)

        if choice.declined and isinstance(outcome, ToolCompleted) and outcome.structured.get("reservado") is False:
            motivo = outcome.structured.get("motivo") or "recusado"
            await updater.cancel(self._message(updater, f"Reserva nao realizada: {motivo}."))
            return
        await self._settle(updater, outcome, paused.tool, paused.arguments, paused.policy, trace)

    # ----------------------------------------------------------------------- #
    # MCP outcome -> Task state                                               #
    # ----------------------------------------------------------------------- #
    async def _settle(
        self,
        updater: TaskUpdater,
        outcome: ToolOutcome,
        tool: str,
        arguments: dict[str, Any],
        policy: str,
        trace: TraceContext,
    ) -> None:
        if isinstance(outcome, ToolInputRequired):
            # THE BRIDGE: MCP input_required becomes A2A TASK_STATE_INPUT_REQUIRED.
            # The requestState stays here, keyed by this Task's id.
            self._paused[updater.task_id] = PausedTask(tool, arguments, outcome, policy, trace)
            await updater.requires_input(self._message(updater, alternatives_line(outcome)))
            return

        if isinstance(outcome, ToolFailed):
            await updater.failed(self._message(updater, outcome.message))
            return

        booking = outcome.structured
        if booking.get("reservado") is not True:
            motivo = booking.get("motivo") or "sem motivo informado"
            await updater.failed(self._message(updater, f"Reserva nao realizada: {motivo}"))
            return

        content = {field: booking.get(field) for field in ARTIFACT_FIELDS}
        content["politica"] = policy  # the version this agent read from politica://uso
        await updater.add_artifact([Part(text=json.dumps(content, ensure_ascii=False))], name=ARTIFACT_NAME)
        await updater.complete(
            self._message(updater, f"Reserva {content['reserva']} confirmada na {content['sala']}.")
        )

    @staticmethod
    def _message(updater: TaskUpdater, text: str):
        return updater.new_agent_message([Part(text=text)])
