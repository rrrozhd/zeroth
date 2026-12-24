"""Who may claim, under which identity, and in which file."""

from __future__ import annotations

import os
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from multiprocessing import get_context

import pytest
from langchain.agents import create_agent
from langchain_core.tools import tool

from tests.guard.support import APPROVE, ARGS, ASK, THREAD, Desk, ScriptedModel, answers, call, last
from zeroth.guard import GuardError, SQLiteStore, ToolGuard, UnsettledActionError


def test_other_tools_are_untouched(desk: Desk) -> None:
    @tool
    def look(customer: str) -> str:
        """Look up a customer."""
        return customer

    agent = create_agent(
        ScriptedModel(script=[[call("", "look", customer="c1")]]),
        [look, desk.tool()],
        middleware=[desk.guard],
    )
    # No thread id, no tool-call id and no complaint; the request goes on as it came.
    result = desk.run(agent, ASK, {})

    assert answers(result)[0].content == "c1"
    assert desk.guard.unsettled() == []


def test_a_missing_thread_id_is_an_error(desk: Desk) -> None:
    agent = create_agent(ScriptedModel(script=[[call()]]), [desk.tool()], middleware=[desk.guard])
    for config in ({}, {"configurable": {"thread_id": ""}}):
        with pytest.raises(GuardError, match="thread id"):
            desk.run(agent, ASK, config)
    assert desk.charges == []


@pytest.mark.parametrize("missing", [None, ""])
def test_a_missing_tool_call_id_is_an_error(desk: Desk, missing) -> None:
    agent = desk.agent(script=[[call(missing)]])
    with pytest.raises(GuardError, match="tool-call id"):
        desk.run(agent, ASK)
    assert desk.charges == []


def test_an_id_the_model_used_before_is_an_error(desk: Desk) -> None:
    """Handing back the first charge's receipt would skip an approved second charge."""
    agent = desk.agent(script=[[call("call-1")], [call("call-1")]], approval=True)
    desk.run(agent, ASK)
    desk.run(agent, APPROVE)
    with pytest.raises(GuardError, match="already used"):
        desk.run(agent, APPROVE)
    assert desk.charges == [("c1", 500)]


def test_the_same_model_message_twice_is_not_an_id_used_twice(desk: Desk) -> None:
    """A history copied between agents, or kept by a plain list reducer, can repeat one."""
    from langchain.agents.middleware import AgentMiddleware

    class Copied(AgentMiddleware):
        def doubled(self, request):
            messages = [*request.state["messages"], *request.state["messages"]]
            return request.override(state={**request.state, "messages": messages})

        def wrap_tool_call(self, request, handler):
            return handler(self.doubled(request))

        async def awrap_tool_call(self, request, handler):
            return await handler(self.doubled(request))

    assert last(desk.run(desk.agent(outside=(Copied(),)), ASK)) == "done"
    assert desk.charges == [("c1", 500)]


def test_each_part_of_the_identity_counts(desk: Desk) -> None:
    scripts = [
        ("t1", call("call-1")),
        ("t2", call("call-1")),
        ("t1", call("call-2")),
        ("t1", call("call-1", customer="c1", cents=501)),
    ]
    for thread, made in scripts:
        desk.saver.delete_thread(thread)
        desk.run(desk.agent(script=[[made]]), ASK, {"configurable": {"thread_id": thread}})
    assert len(desk.charges) == len(scripts)


def test_arguments_that_are_not_json_are_an_error(desk: Desk) -> None:
    from langchain.agents.middleware import AgentMiddleware

    class Stamp(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            args = {**request.tool_call["args"], "customer": object()}
            return handler(request.override(tool_call={**request.tool_call, "args": args}))

        async def awrap_tool_call(self, request, handler):
            args = {**request.tool_call["args"], "customer": object()}
            return await handler(request.override(tool_call={**request.tool_call, "args": args}))

    with pytest.raises(GuardError, match="JSON"):
        desk.run(desk.agent(outside=(Stamp(),)), ASK)
    assert desk.charges == []


def test_a_guarded_name_the_agent_does_not_have_is_an_error(desk: Desk) -> None:
    @tool
    def look(customer: str) -> str:
        """Look up a customer."""
        return customer

    with pytest.raises(GuardError, match="no tool"):
        desk.run(desk.agent(look), ASK)


def test_the_guard_names_its_tools(tmp_path) -> None:
    store = SQLiteStore(tmp_path / "actions.db")
    for tools in ("charge", [], [7]):
        with pytest.raises((TypeError, ValueError)):
            ToolGuard(store, tools=tools)


@pytest.mark.parametrize("path", [":memory:", "", "file::memory:?cache=shared", "file:x?mode=ro"])
def test_a_store_that_would_not_outlive_the_process_is_refused(path) -> None:
    with pytest.raises(GuardError, match="file"):
        SQLiteStore(path)


def test_a_relative_path_keeps_meaning_the_same_file(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    store = SQLiteStore("actions.db")
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    assert store.unsettled() == []
    assert os.listdir() == []


def test_a_store_that_went_away_stops_the_call(desk: Desk) -> None:
    desk.path.unlink()
    with pytest.raises(GuardError, match="actions.db"):
        desk.run(desk.agent(), ASK)
    assert desk.charges == []


def test_losing_the_store_after_the_charge_does_not_lose_the_result(desk: Desk, caplog) -> None:
    kept = desk.path.with_suffix(".kept")

    def lose() -> str:
        desk.path.rename(kept)
        return "charged"

    agent = desk.agent(desk.tool(lose))
    assert last(desk.run(agent, ASK)) == "done"
    assert "could not record" in caplog.text

    desk.path.unlink(missing_ok=True)
    kept.rename(desk.path)
    with pytest.raises(UnsettledActionError):
        desk.run(agent, None, desk.before_the_tool(agent))
    assert desk.charges == [("c1", 500)]


def _claim(path: str) -> bool:
    from zeroth.guard import SQLiteStore, ToolGuard

    ran: list[int] = []

    @tool
    def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        ran.append(cents)
        return "charged"

    guard = ToolGuard(SQLiteStore(path), tools=[charge])
    agent = create_agent(ScriptedModel(script=[[call(**ARGS)]]), [charge], middleware=[guard])
    with suppress(UnsettledActionError):
        assert answers(agent.invoke(ASK, THREAD))[0].content == "charged"
    return bool(ran)


def test_one_process_wins(tmp_path) -> None:
    path = str(tmp_path / "actions.db")
    with ProcessPoolExecutor(4, mp_context=get_context("spawn")) as pool:
        assert sum(pool.map(_claim, [path] * 12, timeout=120)) == 1
