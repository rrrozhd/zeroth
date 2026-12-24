"""The four measured situations, through a real agent and LangChain's own approval step."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.guard.support import APPROVE, ASK, THREAD, Desk, call, last


def test_an_approved_charge_runs_once(desk: Desk) -> None:
    agent = desk.agent(approval=True)
    assert "__interrupt__" in desk.run(agent, ASK)
    assert desk.charges == []

    assert last(desk.run(agent, APPROVE)) == "done"

    assert desk.charges == [("c1", 500)]
    assert desk.guard.unsettled() == []


def test_two_identical_charges_approved_separately_both_run(desk: Desk) -> None:
    agent = desk.agent(script=[[call("call-1")], [call("call-2")]], approval=True)
    desk.run(agent, ASK)
    assert "__interrupt__" in desk.run(agent, APPROVE)
    assert last(desk.run(agent, APPROVE)) == "done"

    assert desk.charges == [("c1", 500), ("c1", 500)]


def test_two_workers_resuming_at_once_charge_once(tmp_path) -> None:
    from zeroth.guard import SQLiteStore, ToolGuard, UnsettledActionError

    desk = Desk(tmp_path, "sync")
    charging, finish = threading.Event(), threading.Event()

    def slow() -> str:
        charging.set()
        assert finish.wait(20)
        return "charged"

    first = desk.agent(desk.tool(slow), approval=True)
    second = desk.agent(
        desk.tool(slow), approval=True, guard=ToolGuard(SQLiteStore(desk.path), tools=["charge"])
    )
    first.invoke(ASK, THREAD)
    results: list[object] = []
    worker = threading.Thread(target=lambda: results.append(first.invoke(APPROVE, THREAD)))
    worker.start()
    assert charging.wait(20)

    with pytest.raises(UnsettledActionError, match="not run again"):
        second.invoke(APPROVE, THREAD)
    finish.set()
    worker.join(20)

    assert desk.charges == [("c1", 500)]
    assert last(results[0]) == "done"
    assert desk.guard.unsettled() == []


async def test_two_async_workers_resuming_at_once_charge_once(tmp_path) -> None:
    from zeroth.guard import SQLiteStore, ToolGuard, UnsettledActionError

    desk = Desk(tmp_path, "async")
    charging, finish = asyncio.Event(), asyncio.Event()

    from langchain_core.tools import tool

    @tool
    async def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        desk.charges.append((customer, cents))
        charging.set()
        await finish.wait()
        return "charged"

    first = desk.agent(charge, approval=True)
    second = desk.agent(
        charge, approval=True, guard=ToolGuard(SQLiteStore(desk.path), tools=[charge])
    )
    await first.ainvoke(ASK, THREAD)
    worker = asyncio.create_task(first.ainvoke(APPROVE, THREAD))
    await asyncio.wait_for(charging.wait(), 20)

    with pytest.raises(UnsettledActionError):
        await second.ainvoke(APPROVE, THREAD)
    finish.set()

    assert last(await asyncio.wait_for(worker, 20)) == "done"
    assert desk.charges == [("c1", 500)]


CRASH = """
import asyncio, os, signal, sqlite3, sys, time
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from tests.guard.support import APPROVE, ASK, THREAD, ScriptedModel, call
from zeroth.guard import SQLiteStore, ToolGuard

folder, mode, step = sys.argv[1:]

def effect():
    with open(f"{folder}/charges.txt", "a") as ledger:
        ledger.write("c1 500\\n")
        ledger.flush()
        os.fsync(ledger.fileno())
    if step == "crash":
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(20)  # nothing may run while the kill lands
    return "charged"

@tool
def charge(customer: str, cents: int) -> str:
    "Charge a customer."
    return effect()

@tool("charge")
async def acharge(customer: str, cents: int) -> str:
    "Charge a customer."
    return effect()

given = {"start": ASK, "confirm": None}.get(step, APPROVE)
guard = ToolGuard(SQLiteStore(f"{folder}/actions.db"), tools=["charge"])
if step == "confirm":
    [action] = guard.unsettled()
    assert (action.state, action.tool, action.arguments) == (
        "in_flight", "charge", {"customer": "c1", "cents": 500})
    guard.went_through(action.id, "charged", by="ana")

def build(saver, body):
    return create_agent(ScriptedModel(script=[[call()]]), [body], checkpointer=saver,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={"charge": True}), guard])

async def main():
    async with AsyncSqliteSaver.from_conn_string(f"{folder}/checkpoints.db") as saver:
        return await build(saver, acharge).ainvoke(given, THREAD)

if mode == "sync":
    connection = sqlite3.connect(f"{folder}/checkpoints.db", check_same_thread=False)
    result = build(SqliteSaver(connection), charge).invoke(given, THREAD)
else:
    result = asyncio.run(main())
print(result["messages"][-1].content)
"""


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("second_delivery", [True, False])
def test_a_crash_after_the_charge_is_never_repeated(tmp_path, mode, second_delivery) -> None:
    root = Path(__file__).parents[2]
    paths = [str(root), str(root / "packaging" / "guard" / "src")]

    def step(name: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", CRASH, str(tmp_path), mode, name],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(paths)},
            capture_output=True,
            text=True,
            timeout=60,
        )

    started = step("start")
    assert started.returncode == 0, started.stderr
    assert step("crash").returncode == -signal.SIGKILL
    if second_delivery:
        assert "UnsettledActionError" in step("resume").stderr
    finished = step("confirm")

    assert finished.stdout.strip().endswith("done"), finished.stderr
    assert (tmp_path / "charges.txt").read_text() == "c1 500\n"
