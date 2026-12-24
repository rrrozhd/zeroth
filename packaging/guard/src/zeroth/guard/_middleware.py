"""The middleware: claim before the tool runs, record how it ended, settle by hand."""

from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
import json
import logging
import threading
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.errors import GraphInterrupt
from langgraph.types import Command
from zeroth.guard._store import Action, ActionStore, GuardError, Result

try:
    from langgraph.errors import is_invalid_resume
except ImportError:  # LangGraph without interrupt(response_schema=...) never raises one

    def is_invalid_resume(error: BaseException) -> bool:
        """Say no: this LangGraph cannot reject an answer to an interrupt."""
        return False


logger = logging.getLogger("zeroth.guard")

# The serializer LangGraph's own checkpoints use, so a stored result is the one a
# saved run would have had.
_serializer = JsonPlusSerializer()


class UnsettledActionError(GuardError):
    """A repeated call was not run, because nobody knows how the first one ended."""

    def __init__(self, action: Action) -> None:
        """Explain which ``action`` is open and how to close it."""
        self.action = action
        outcome = (
            "is still running or was cut off"
            if action.state == "in_flight"
            else "ended with an unknown outcome"
        )
        super().__init__(
            f"{action.tool} (tool call {action.tool_call_id}, thread {action.thread_id}) "
            f"{outcome}, so it was not run again. Check whether it happened, then settle "
            f"action {action.id} with ToolGuard.went_through() or ToolGuard.did_not_happen()."
        )


class ToolGuard(AgentMiddleware):
    """Run each approved call of the named tools at most once per approval.

    Put it **last** in the middleware list. LangChain nests the first entry
    outermost, so anything after the guard sits between it and the tool, and
    could swap the tool or its arguments where the guard cannot see.
    """

    def __init__(self, store: ActionStore, *, tools: Iterable[BaseTool | str]) -> None:
        """Guard ``tools``, the ones with side effects, given as tools or names."""
        super().__init__()
        if isinstance(tools, (str, BaseTool)):
            raise TypeError("tools must be a list of tools or tool names")
        names = [tool.name if isinstance(tool, BaseTool) else tool for tool in tools]
        if not names or not all(isinstance(name, str) and name for name in names):
            raise ValueError("name at least one tool, each as a tool or its name")
        self.tools = []  # AgentMiddleware's own field: tools to add to the agent
        self._store = store
        self._names = frozenset(names)

    def wrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Any]
    ) -> Any:
        """Claim, run and record one tool call."""
        if not self._guards(request):
            return handler(request)
        key, action = _identify(request)
        watched = _Watched(request.tool)
        taken = self._store.claim(key, action)
        if taken is not None:
            return _repeat(*taken)
        try:
            result = handler(request.override(tool=watched.tool))
        except BaseException as error:
            self._raised(action, watched, error)
            raise
        return self._returned(action, watched, result)

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[Any]]
    ) -> Any:
        """Claim, run and record one tool call without blocking the event loop."""
        if not self._guards(request):
            return await handler(request)
        key, action = _identify(request)
        watched = _Watched(request.tool)
        taken, cancelled = await _see_through(self._store.claim, key, action)
        if cancelled:
            if taken is None:
                await _see_through(self._store.release, action.id)
            raise asyncio.CancelledError
        if taken is not None:
            return _repeat(*taken)
        try:
            result = await handler(request.override(tool=watched.tool))
        except BaseException as error:
            await _see_through(self._raised, action, watched, error)
            raise
        result, cancelled = await _see_through(self._returned, action, watched, result)
        if cancelled:
            raise asyncio.CancelledError
        return result

    def unsettled(self) -> list[Action]:
        """List the actions whose outcome nobody has recorded, oldest first.

        An action that is simply running right now is listed too, as ``in_flight``.
        """
        return self._store.unsettled()

    def went_through(self, action_id: str, result: str | ToolMessage, *, by: str) -> None:
        """Record that the action happened, with the result the run should continue with.

        This is safe while the first worker may still be alive: nothing runs again,
        and that worker cannot replace what ``by`` recorded.
        """
        action = self._open(action_id, by)
        if isinstance(result, str):
            result = ToolMessage(result, name=action.tool, tool_call_id=action.tool_call_id)
        if not isinstance(result, ToolMessage) or result.tool_call_id != action.tool_call_id:
            raise GuardError(f"give the text or the ToolMessage that answers {action.tool_call_id}")
        stored = _store_form(result)
        if stored is None:
            raise GuardError("this ToolMessage could not be stored; record its text instead")
        self._settle(action, by, stored)

    def did_not_happen(self, action_id: str, *, by: str, worker_stopped: bool = False) -> None:
        """Record that the action had no effect, so its next delivery runs it again.

        An ``in_flight`` action needs ``worker_stopped=True`` as well. The outside
        service showing no charge yet proves nothing while the first worker may
        still be about to make it, and then the next delivery would make another.
        Pass it only once that process, and any thread it left behind, is gone.
        """
        action = self._open(action_id, by)
        if action.state == "in_flight" and not worker_stopped:
            raise GuardError(
                f"action {action_id} may still be running, and calling it off could make it "
                "happen twice. Stop its worker first, then pass worker_stopped=True."
            )
        self._settle(action, by, None)

    def _guards(self, request: ToolCallRequest) -> bool:
        return request.tool_call["name"] in self._names or (
            request.tool is not None and request.tool.name in self._names
        )

    def _open(self, action_id: str, by: str) -> Action:
        if not isinstance(by, str) or not by.strip():
            raise GuardError("a decision needs the name of the person who made it")
        entry = self._store.find(action_id)
        if entry is None or entry[0].state == "done":
            raise GuardError(f"there is no unsettled action {action_id}")
        return entry[0]

    def _settle(self, action: Action, by: str, result: Result | None) -> None:
        if not self._store.settle(action.id, action.state, by.strip(), result):
            raise GuardError(f"action {action.id} changed meanwhile; list unsettled() again")

    def _raised(self, action: Action, watched: _Watched, error: BaseException) -> None:
        """Record a call that ended in an exception, which the caller re-raises."""
        if watched.refused or isinstance(error, GraphInterrupt) or is_invalid_resume(error):
            self._record(self._store.release, action.id)
        elif isinstance(error, asyncio.CancelledError):
            # Only the waiting stopped. A thread the tool runs in carries on.
            detail = "cancelled while the tool was running"
            self._record(self._store.update, action.id, "in_flight", detail)
        else:
            self._record(self._store.update, action.id, "unknown", _brief(error))

    def _returned(self, action: Action, watched: _Watched, result: Any) -> Any:
        """Record a call that returned, and return what the run should see."""
        if watched.refused:
            self._record(self._store.release, action.id)
            return result
        failure = _failure(result, action.tool_call_id)
        stored = _store_form(result)
        if failure is not None:
            outcome = ("unknown", f"the tool answered with an error: {_brief(failure.content)}")
        elif stored is None:
            outcome = ("unknown", f"it returned {_brief(result)}, which could not be stored")
        else:
            outcome = ("done", None, stored)
        if self._record(self._store.update, action.id, *outcome):
            return result
        entry = self._store.find(action.id)
        if entry is not None and entry[1] is not None:
            return _restore(entry[1])
        if failure is not None:
            return result
        raise GuardError(
            f"{action.tool} (tool call {action.tool_call_id}, thread {action.thread_id}) was "
            f"recorded as 'did not happen' while it was still running, but it has now returned "
            f"{_brief(result)}. It may have happened twice: check before going on."
        )

    @staticmethod
    def _record(write: Callable[..., bool], *args: Any) -> bool:
        """Write down what happened, and say whether the record still was ours to write.

        If the store fails here, the tool has already run. Its record stays in
        flight, which blocks repeats, so the run may keep the answer it has.
        """
        try:
            return write(*args)
        except GuardError:
            logger.exception("could not record how action %s ended; it stays in flight", args[0])
            return True


class _Watched:
    """A stand-in for a tool that notices whether the tool's own code was reached.

    LangChain turns refused arguments and a ``ValidationError`` from inside the
    tool into the same error message, but only the first is certain to have had no
    effect. So the stand-in reports a refusal only when it saw the argument check
    fail and never saw the tool's own code start.

    It also lets that code start once. A retry nested inside the guard would
    otherwise repeat the effect under a single claim.

    A tool class that replaces LangChain's way of running tools could act anywhere,
    so for one of those the whole call counts as its code and no refusal is reported.
    """

    _STEPS = ("invoke", "ainvoke", "run", "arun", "_to_args_and_kwargs", "_parse_input")

    def __init__(self, tool: BaseTool) -> None:
        self._check_failed = False
        self._started = threading.Lock()
        steps = (getattr(type(tool), step, None) for step in self._STEPS)
        if all(getattr(step, "__module__", "").startswith("langchain_core.") for step in steps):
            watched = {
                "_parse_input": self._checking(tool._parse_input),
                "_run": self._starting(tool._run),
                "_arun": self._starting(tool._arun),
            }
        else:
            watched = {
                "invoke": self._starting(tool.invoke),
                "ainvoke": self._starting(tool.ainvoke),
            }
        # A shallow copy whose steps call the original, so state the tool keeps on
        # itself while running is not lost with the copy.
        self.tool = copy.copy(tool)
        vars(self.tool).update(watched)

    @property
    def refused(self) -> bool:
        return self._check_failed and not self._started.locked()

    def _checking(self, check: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(check)
        def checked(*args: Any, **kwargs: Any) -> Any:
            try:
                return check(*args, **kwargs)
            except BaseException:
                self._check_failed = True
                raise

        return checked

    def _starting(self, body: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(body)
        def started(*args: Any, **kwargs: Any) -> Any:
            if not self._started.acquire(blocking=False):
                raise GuardError(
                    f"{self.tool.name} was started twice under one claim. Something between the "
                    "guard and the tool retries it: put ToolGuard last in the middleware list."
                )
            return body(*args, **kwargs)

        return started


def _identify(request: ToolCallRequest) -> tuple[str, Action]:
    """Name the call, or refuse one that could not be recognised when it comes back."""
    call = request.tool_call
    config = getattr(request.runtime, "config", None) or {}
    thread_id = (config.get("configurable") or {}).get("thread_id")
    if thread_id in (None, ""):
        raise GuardError(
            f"{call['name']} is guarded and needs a thread id to recognise a repeated call: "
            'pass config={"configurable": {"thread_id": ...}}'
        )
    if not call.get("id"):
        raise GuardError(f"{call['name']} is guarded, but the model gave no tool-call id")
    if request.tool is None:
        raise GuardError(
            f"{call['name']} is guarded, but the agent has no tool of that name. Middleware that "
            "supplies tools itself must come before ToolGuard."
        )
    if _identical_calls(request) > 1:
        raise GuardError(
            f"tool-call id {call['id']} was already used in this thread for the same call, so "
            "this one cannot be told from a repeat. The model must give every call a new id."
        )
    identity = [str(thread_id), call["id"], call["name"], call["args"]]
    try:
        encoded = json.dumps(identity, sort_keys=True)
    except (TypeError, ValueError) as error:
        raise GuardError(f"{call['name']} is guarded and needs JSON arguments: {error}") from error
    action = Action(
        id=uuid.uuid4().hex,
        thread_id=str(thread_id),
        tool_call_id=call["id"],
        tool=call["name"],
        arguments=call["args"],
        state="in_flight",
        detail=None,
        started_at=datetime.now(UTC),
    )
    return hashlib.sha256(encoded.encode()).hexdigest(), action


def _identical_calls(request: ToolCallRequest) -> int:
    """Count how often the model asked for this very call, id included.

    A history can hold one model message twice, so each message id counts once.
    """
    state = request.state
    if isinstance(state, dict):
        state = state.get("messages")
    elif not isinstance(state, list):
        state = getattr(state, "messages", None)
    wanted = [request.tool_call[part] for part in ("id", "name", "args")]
    asked = {
        message.id or position: message.tool_calls
        for position, message in enumerate(state or ())
        if isinstance(message, AIMessage)
    }
    return sum(
        [call["id"], call["name"], call["args"]] == wanted
        for calls in asked.values()
        for call in calls
    )


def _repeat(action: Action, result: Result | None) -> Any:
    if result is None:
        raise UnsettledActionError(action)
    return _restore(result)


def _store_form(result: Any) -> Result | None:
    """Serialize a result, or return ``None`` if it would not come back the same.

    The test is a second round trip, not ``==``: like a checkpoint, this returns
    tuples as lists, and even a plain ``Command`` holds an empty tuple.
    """
    try:
        stored = _serializer.dumps_typed(result)
        again = _serializer.dumps_typed(_serializer.loads_typed(stored))
    except Exception:
        return None
    return stored if again == stored else None


def _restore(result: Result) -> Any:
    try:
        return _serializer.loads_typed(result)
    except Exception as error:
        raise GuardError(f"the stored result could not be read back: {error}") from error


def _failure(result: Any, tool_call_id: str) -> ToolMessage | None:
    """Find the error message that answers this call, not one from a history it returns."""
    for message in _messages(result):
        if message.status == "error" and (
            message is result or message.tool_call_id == tool_call_id
        ):
            return message
    return None


def _messages(result: Any) -> list[ToolMessage]:
    """Find the tool messages in anything a tool may return: one, a Command, or a list."""
    if isinstance(result, Command):
        update = result.update
        return _messages(update.get("messages") if isinstance(update, dict) else update)
    if isinstance(result, (list, tuple)):
        return [message for item in result for message in _messages(item)]
    return [result] if isinstance(result, ToolMessage) else []


def _brief(value: Any) -> str:
    if isinstance(value, ToolMessage):
        value = value.content
    text = f"{type(value).__name__}: {value}" if isinstance(value, BaseException) else str(value)
    return text if len(text) <= 500 else text[:500] + "..."


async def _see_through(write: Callable[..., Any], *args: Any) -> tuple[Any, bool]:
    """Run a store call off the event loop, to its end even if we are cancelled.

    Returns what it returned and whether a cancellation is owed to the caller.
    Leaving early would lose track of a claim that is being written.
    """
    loop = asyncio.get_running_loop()
    # A plain future: closing the loop cancels every task, but not this.
    future = loop.run_in_executor(None, functools.partial(write, *args))
    cancelled = False
    while not future.done():
        try:
            await asyncio.wait([future])
        except asyncio.CancelledError:
            cancelled = True
    return future.result(), cancelled
