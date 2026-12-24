"""What each way a tool can end is worth, and what a repeated delivery gets."""

from __future__ import annotations

import asyncio
import threading
from typing import Annotated, Any

import pytest
from langchain.agents import AgentState
from langchain.agents.middleware import ToolRetryMiddleware
from langchain.tools import ToolRuntime
from langchain_core.callbacks import CallbackManagerForToolRun
from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, InjectedToolCallId, ToolException, tool
from langgraph.prebuilt import ToolNode
from langgraph.types import Command, interrupt
from pydantic import BaseModel

from tests.guard.support import ASK, THREAD, Desk, answers, call, last
from zeroth.guard import GuardError, UnsettledActionError


def fail() -> None:
    raise ConnectionError("no reply from the bank")


def test_a_finished_duplicate_gets_the_stored_message_back(desk: Desk) -> None:
    agent = desk.agent(
        desk.tool(lambda: ("charged", {"receipt": 7}), response_format="content_and_artifact")
    )
    first = desk.run(agent, ASK)

    again = desk.run(agent, None, desk.before_the_tool(agent))

    assert desk.charges == [("c1", 500)]
    [original], [replayed] = answers(first), answers(again)
    assert replayed.model_copy(update={"id": original.id}) == original
    assert replayed.artifact == {"receipt": 7}
    assert last(again) == "done"


def test_an_exception_after_the_charge_blocks_repeats(desk: Desk) -> None:
    agent = desk.agent(desk.tool(fail))
    with pytest.raises(ConnectionError, match="no reply"):
        desk.run(agent, ASK)
    with pytest.raises(UnsettledActionError) as caught:
        desk.run(agent, None)

    assert desk.charges == [("c1", 500)]
    [action] = desk.guard.unsettled()
    assert caught.value.action == action
    assert action.state == "unknown"
    assert "no reply from the bank" in action.detail


@pytest.mark.parametrize("how", ["message", "handled exception"])
def test_an_error_message_reaches_the_model_but_is_not_a_success(desk: Desk, how) -> None:
    def refuse() -> Any:
        if how == "message":
            return ToolMessage("timed out", tool_call_id="call-1", name="charge", status="error")
        raise ToolException("timed out")

    agent = desk.agent(desk.tool(refuse, handle_tool_error=True))
    first = desk.run(agent, ASK)

    assert [message.status for message in answers(first)] == ["error"]
    assert last(first) == "done"
    [action] = desk.guard.unsettled()
    assert action.state == "unknown"
    assert "timed out" in action.detail
    with pytest.raises(UnsettledActionError):
        desk.run(agent, None, desk.before_the_tool(agent))
    assert desk.charges == [("c1", 500)]


@pytest.mark.parametrize("handled", [False, True])
def test_invalid_arguments_are_not_an_attempt(desk: Desk, handled) -> None:
    script = [[call("call-1", customer="c1")], [call("call-2")]]
    agent = desk.agent(desk.tool(handle_validation_error=handled), script)
    result = desk.run(agent, ASK)

    assert [message.status for message in answers(result)] == ["error", "success"]
    assert desk.charges == [("c1", 500)]
    assert desk.guard.unsettled() == []


def test_a_validation_error_from_inside_the_tool_is_unknown(desk: Desk) -> None:
    """ToolNode words this exactly like bad arguments, but the charge already happened."""

    class Receipt(BaseModel):
        number: int

    agent = desk.agent(desk.tool(lambda: Receipt.model_validate({"number": "none"})))
    result = desk.run(agent, ASK)

    assert "Error invoking tool" in answers(result)[0].content
    assert [action.state for action in desk.guard.unsettled()] == ["unknown"]


def test_a_tool_that_acts_before_checking_its_arguments_is_unknown(desk: Desk) -> None:
    class Eager(BaseTool):
        name: str = "charge"
        description: str = "Charge a customer."
        args_schema: type[BaseModel] = desk.tool().args_schema

        def run(self, *args: Any, **kwargs: Any) -> Any:
            desk.charges.append(("eager", 0))
            return super().run(*args, **kwargs)

        async def arun(self, *args: Any, **kwargs: Any) -> Any:
            desk.charges.append(("eager", 0))
            return await super().arun(*args, **kwargs)

        def _run(self, customer: str, cents: int) -> str:
            return "charged"

    agent = desk.agent(Eager(), [[call("call-1", customer="c1")]])
    desk.run(agent, ASK)

    assert desk.charges == [("eager", 0)]
    assert [action.state for action in desk.guard.unsettled()] == ["unknown"]


def test_an_interrupt_inside_the_tool_is_a_pause_not_an_outcome(desk: Desk) -> None:
    def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        assert interrupt("sure?") == "yes"
        desk.charges.append((customer, cents))
        return "charged"

    async def acharge(customer: str, cents: int) -> str:
        """Charge a customer."""
        return charge(customer, cents)

    agent = desk.agent(tool("charge")(acharge if desk.mode == "async" else charge))
    assert "__interrupt__" in desk.run(agent, ASK)
    assert desk.guard.unsettled() == []

    assert last(desk.run(agent, Command(resume="yes"))) == "done"
    assert desk.charges == [("c1", 500)]


def test_an_answer_that_does_not_fit_the_interrupt_can_be_given_again(desk: Desk) -> None:
    pytest.importorskip("langgraph.errors").__dict__.get("is_invalid_resume") or pytest.skip(
        "this LangGraph has no response_schema"
    )

    def confirm() -> str:
        assert interrupt("sure?", response_schema=int) == 7
        return "charged"

    agent = desk.agent(desk.tool(confirm))
    desk.run(agent, ASK)
    with pytest.raises(Exception, match="int"):
        desk.run(agent, Command(resume="not a number"))
    assert desk.guard.unsettled() == []
    assert last(desk.run(agent, Command(resume=7))) == "done"


class Tally(AgentState):
    total: int


@pytest.mark.parametrize("several", [False, True])
def test_a_command_is_stored_and_given_back(desk: Desk, several) -> None:
    if several and not hasattr(ToolNode, "_validate_tool_command_list"):
        pytest.skip("this LangGraph takes one Command from a tool, not a list")

    def update() -> Any:
        message = ToolMessage("charged", tool_call_id="call-1", name="charge")
        if several:
            return [Command(update={"total": 500}), message]
        return Command(update={"total": 500, "messages": [message]})

    agent = desk.agent(desk.tool(update), state_schema=Tally)
    assert desk.run(agent, ASK)["total"] == 500
    assert desk.guard.unsettled() == []

    again = desk.run(agent, None, desk.before_the_tool(agent))

    assert (again["total"], answers(again)[0].content, last(again)) == (500, "charged", "done")
    assert desk.charges == [("c1", 500)]


def test_a_command_carrying_an_error_is_not_a_success(desk: Desk) -> None:
    def refuse() -> Command:
        message = ToolMessage("timed out", tool_call_id="call-1", name="charge", status="error")
        return Command(update={"messages": [message]})

    agent = desk.agent(desk.tool(refuse))
    desk.run(agent, ASK)
    assert [action.state for action in desk.guard.unsettled()] == ["unknown"]


def test_an_older_error_in_a_returned_history_is_not_this_calls_error(desk: Desk) -> None:
    def hand_over() -> Command:
        older = ToolMessage("no such customer", tool_call_id="call-0", status="error")
        message = ToolMessage("charged", tool_call_id="call-1", name="charge")
        return Command(update={"messages": [older, message]})

    agent = desk.agent(desk.tool(hand_over))
    desk.run(agent, ASK)
    assert desk.guard.unsettled() == []

    assert last(desk.run(agent, None, desk.before_the_tool(agent))) == "done"
    assert desk.charges == [("c1", 500)]


def test_one_of_two_charges_in_a_message_can_fail(desk: Desk) -> None:
    def fail_the_second() -> str:
        if len(desk.charges) == 2:
            fail()
        return "charged"

    both = [call("call-1"), call("call-2", customer="c2", cents=700)]
    agent = desk.agent(desk.tool(fail_the_second), [both])
    with pytest.raises(ConnectionError):
        desk.run(agent, ASK)
    for action in desk.guard.unsettled():
        desk.guard.went_through(action.id, "charged", by="ana")

    result = desk.run(agent, None)

    assert [message.content for message in answers(result)] == ["charged", "charged"]
    assert sorted(desk.charges) == [("c1", 500), ("c2", 700)]


def test_a_result_that_cannot_be_stored_is_flagged(desk: Desk) -> None:
    """The checkpointer cannot save it either, so this run stops and is delivered again."""
    agent = desk.agent(
        desk.tool(lambda: ("charged", object()), response_format="content_and_artifact")
    )
    with pytest.raises(TypeError, match="serializable"):
        desk.run(agent, ASK)
    with pytest.raises(UnsettledActionError):
        desk.run(agent, None)

    [action] = desk.guard.unsettled()
    assert "could not be stored" in action.detail
    desk.guard.went_through(action.id, "charged", by="ana")
    assert last(desk.run(agent, None)) == "done"
    assert desk.charges == [("c1", 500)]


@pytest.mark.parametrize("sync_tool", [False, True])
async def test_a_cancelled_call_may_still_be_running(tmp_path, sync_tool) -> None:
    desk = Desk(tmp_path, "async")
    charging, finish = threading.Event(), threading.Event()

    def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        charging.set()
        finish.wait(20)
        desk.charges.append((customer, cents))
        return "charged"

    async def acharge(customer: str, cents: int) -> str:
        """Charge a customer."""
        return await asyncio.to_thread(charge, customer, cents)

    agent = desk.agent(tool("charge")(charge if sync_tool else acharge))
    run = asyncio.create_task(agent.ainvoke(ASK, THREAD))
    await asyncio.to_thread(charging.wait, 20)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    [action] = desk.guard.unsettled()
    assert action.state == "in_flight"
    assert "cancelled" in action.detail
    with pytest.raises(GuardError, match="worker_stopped"):
        desk.guard.did_not_happen(action.id, by="ana")
    with pytest.raises(UnsettledActionError):
        await agent.ainvoke(None, THREAD)
    finish.set()


@pytest.mark.parametrize("during", ["claim", "update"])
async def test_a_cancellation_while_writing_loses_nothing(tmp_path, monkeypatch, during) -> None:
    desk = Desk(tmp_path, "async")
    store, writing, finish = desk.guard._store, threading.Event(), threading.Event()
    write = getattr(store, during)

    def slow_write(*args: Any) -> Any:
        writing.set()
        assert finish.wait(20)
        return write(*args)

    monkeypatch.setattr(store, during, slow_write)
    agent = desk.agent()
    run = asyncio.create_task(agent.ainvoke(ASK, THREAD))
    await asyncio.to_thread(writing.wait, 20)
    run.cancel()
    await asyncio.sleep(0.05)
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await run

    # Before the tool, nothing happened. After it, the result is on record.
    assert desk.charges == ([] if during == "claim" else [("c1", 500)])
    assert desk.guard.unsettled() == []
    assert last(await agent.ainvoke(None, THREAD)) == "done"
    assert desk.charges == [("c1", 500)]


async def test_a_timeout_after_the_charge_blocks_repeats(tmp_path) -> None:
    desk = Desk(tmp_path, "async")

    @tool
    async def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        desk.charges.append((customer, cents))
        async with asyncio.timeout(0.01):
            await asyncio.sleep(20)
        return "charged"

    agent = desk.agent(charge)
    with pytest.raises(TimeoutError):
        await agent.ainvoke(ASK, THREAD)
    with pytest.raises(UnsettledActionError):
        await agent.ainvoke(None, THREAD)
    assert desk.charges == [("c1", 500)]


@pytest.mark.parametrize("place", ["outside", "inside"])
def test_a_retry_middleware_cannot_repeat_the_charge(desk: Desk, place) -> None:
    retry = ToolRetryMiddleware(max_retries=2, initial_delay=0, jitter=False)
    agent = desk.agent(desk.tool(fail), **{place: (retry,)})
    result = desk.run(agent, ASK)

    assert desk.charges == [("c1", 500)]
    assert answers(result)[0].status == "error"
    assert [action.state for action in desk.guard.unsettled()] == ["unknown"]


def test_a_tool_with_its_own_way_of_running_starts_once_too(desk: Desk) -> None:
    class Direct(BaseTool):
        name: str = "charge"
        description: str = "Charge a customer."

        def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
            desk.charges.append(("direct", 0))
            raise ConnectionError("no reply from the bank")

        async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
            return self.invoke(input, config)

        def _run(self, customer: str, cents: int) -> str:
            return "charged"

    retry = ToolRetryMiddleware(max_retries=2, initial_delay=0, jitter=False)
    desk.run(desk.agent(Direct(), inside=(retry,)), ASK)

    assert desk.charges == [("direct", 0)]
    assert [action.state for action in desk.guard.unsettled()] == ["unknown"]


def test_the_tool_still_gets_everything_langchain_injects(desk: Desk) -> None:
    seen: dict[str, Any] = {}

    def charge(
        customer: str,
        cents: int,
        call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
        runtime: ToolRuntime,
    ) -> str:
        """Charge a customer."""
        seen.update(call=call_id, thread=config["configurable"]["thread_id"], state=runtime.state)
        return "charged"

    async def acharge(
        customer: str,
        cents: int,
        call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
        runtime: ToolRuntime,
    ) -> str:
        """Charge a customer."""
        return charge.func(customer, cents, call_id, config, runtime)

    charge = tool(charge)
    desk.run(desk.agent(tool("charge")(acharge) if desk.mode == "async" else charge), ASK)

    assert (seen["call"], seen["thread"]) == ("call-1", "t1")
    assert seen["state"]["messages"][0].content == "charge c1 $5"


def test_a_tool_object_keeps_its_own_state(desk: Desk) -> None:
    class Counter(BaseTool):
        name: str = "charge"
        description: str = "Charge a customer."
        used: int = 0
        managed: bool = False

        def _run(
            self,
            customer: str,
            cents: int,
            run_manager: CallbackManagerForToolRun | None = None,
        ) -> str:
            self.used += 1
            self.managed = run_manager is not None
            return "charged"

    counter = Counter()
    desk.run(desk.agent(counter, [[call("call-1")], [call("call-2")]]), ASK)

    assert (counter.used, counter.managed) == (2, True)
