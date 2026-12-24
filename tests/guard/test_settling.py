"""A person decides what happened, and that decision holds."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from tests.guard.support import ASK, THREAD, Desk, answers, last
from tests.guard.test_outcomes import fail
from zeroth.guard import GuardError, UnsettledActionError


def stop_after_the_charge(desk: Desk):
    outcomes = iter([fail, lambda: "charged on the second try"])
    agent = desk.agent(desk.tool(lambda: next(outcomes)()))
    with pytest.raises(ConnectionError):
        desk.run(agent, ASK)
    [action] = desk.guard.unsettled()
    return agent, action


def decisions(desk: Desk) -> list[tuple[str, str, str]]:
    with sqlite3.connect(desk.path) as connection:
        return connection.execute(
            'SELECT action_id, decision, "by" FROM guard_settlements'
        ).fetchall()


def test_it_went_through(desk: Desk) -> None:
    agent, action = stop_after_the_charge(desk)
    desk.guard.went_through(action.id, "receipt 7, from the bank's site", by="ana")

    result = desk.run(agent, None)

    assert last(result) == "done"
    [message] = answers(result)
    assert message.content == "receipt 7, from the bank's site"
    assert (message.tool_call_id, message.name) == ("call-1", "charge")
    assert desk.charges == [("c1", 500)]
    assert desk.guard.unsettled() == []
    assert decisions(desk) == [(action.id, "went through", "ana")]


def test_it_did_not_happen(desk: Desk) -> None:
    agent, action = stop_after_the_charge(desk)
    desk.guard.did_not_happen(action.id, by="ana")
    assert desk.guard.unsettled() == []

    result = desk.run(agent, None)

    assert answers(result)[0].content == "charged on the second try"
    assert len(desk.charges) == 2
    assert decisions(desk) == [(action.id, "did not happen", "ana")]


def test_a_decision_needs_a_name_and_an_open_action(desk: Desk) -> None:
    agent, action = stop_after_the_charge(desk)
    for by in ("", "  ", None):
        with pytest.raises(GuardError, match="name"):
            desk.guard.went_through(action.id, "charged", by=by)
        with pytest.raises(GuardError, match="name"):
            desk.guard.did_not_happen(action.id, by=by)
    with pytest.raises(GuardError, match="no unsettled action"):
        desk.guard.went_through("nonsense", "charged", by="ana")

    desk.guard.went_through(action.id, "charged", by="ana")
    with pytest.raises(GuardError, match="no unsettled action"):
        desk.guard.did_not_happen(action.id, by="bob", worker_stopped=True)
    assert last(desk.run(agent, None)) == "done"


def test_an_old_decision_cannot_free_a_new_attempt(desk: Desk) -> None:
    """The id names one attempt, so a stale screen cannot release a later one."""
    agent, first = stop_after_the_charge(desk)
    desk.guard.did_not_happen(first.id, by="ana")
    agent = desk.agent(desk.tool(fail))
    with pytest.raises(ConnectionError):
        desk.run(agent, None)

    with pytest.raises(GuardError, match="no unsettled action"):
        desk.guard.did_not_happen(first.id, by="bob", worker_stopped=True)
    with pytest.raises(UnsettledActionError):
        desk.run(agent, None)


def test_a_recorded_message_must_answer_the_same_call(desk: Desk) -> None:
    from langchain_core.messages import ToolMessage

    agent, action = stop_after_the_charge(desk)
    with pytest.raises(GuardError, match="call-1"):
        desk.guard.went_through(action.id, ToolMessage("x", tool_call_id="call-9"), by="ana")
    message = ToolMessage("receipt 7", tool_call_id="call-1", artifact={"receipt": 7})
    desk.guard.went_through(action.id, message, by="ana")
    assert answers(desk.run(agent, None))[0].artifact == {"receipt": 7}


@pytest.fixture
def slow_worker(tmp_path):
    """A worker held between the charge and its return, so a person can decide first."""
    desk = Desk(tmp_path, "sync")
    charging, finish = threading.Event(), threading.Event()
    outcome: dict[str, object] = {}

    def hold() -> str:
        charging.set()
        assert finish.wait(20)
        return "charged by the first worker"

    agent = desk.agent(desk.tool(hold))

    def work() -> None:
        try:
            outcome["result"] = agent.invoke(ASK, THREAD)
        except Exception as error:
            outcome["error"] = error

    worker = threading.Thread(target=work)
    worker.start()
    assert charging.wait(20)

    def release() -> dict[str, object]:
        finish.set()
        worker.join(20)
        return outcome

    yield desk, release
    release()


def test_freeing_a_running_action_needs_a_second_confirmation(slow_worker) -> None:
    desk, release = slow_worker
    [action] = desk.guard.unsettled()
    assert action.state == "in_flight"
    with pytest.raises(GuardError, match="worker_stopped"):
        desk.guard.did_not_happen(action.id, by="ana")
    assert [action.id for action in desk.guard.unsettled()] == [action.id]
    assert last(release()["result"]) == "done"
    assert desk.guard.unsettled() == []


def test_a_late_worker_cannot_replace_it_went_through(slow_worker) -> None:
    desk, release = slow_worker
    [action] = desk.guard.unsettled()
    desk.guard.went_through(action.id, "receipt 7", by="ana")

    result = release()["result"]

    assert answers(result)[0].content == "receipt 7"
    assert decisions(desk) == [(action.id, "went through", "ana")]


def test_a_late_worker_says_so_when_it_did_happen_after_all(slow_worker) -> None:
    desk, release = slow_worker
    [action] = desk.guard.unsettled()
    desk.guard.did_not_happen(action.id, by="ana", worker_stopped=True)

    error = release()["error"]

    assert isinstance(error, GuardError)
    assert "did not happen" in str(error)
    assert "charged by the first worker" in str(error)
    assert desk.guard.unsettled() == []
