"""The README's code runs as written, and its promises stay modest."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from langchain_core.tools import tool

from tests.guard.support import ScriptedModel, call, last
from zeroth.guard import UnsettledActionError

README = Path(__file__).parents[2] / "packaging" / "guard" / "README.md"


@pytest.fixture
def blocks(tmp_path, monkeypatch) -> list[str]:
    monkeypatch.chdir(tmp_path)
    example, imports, *settling = re.findall(
        r"```python\n(.*?)```", README.read_text(encoding="utf-8"), re.DOTALL
    )
    return [imports, example, *settling]


@pytest.mark.parametrize("decision", ["went through", "did not happen"])
def test_the_example_charges_once_and_an_unknown_outcome_can_be_settled(
    blocks, capsys, decision
) -> None:
    imports, example, went_through, did_not_happen = blocks
    charges: list[int] = []

    @tool
    def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        charges.append(cents)
        if len(charges) == 1:
            raise ConnectionError("no reply from the bank")
        return "charged"

    names = {"charge": charge, "model": ScriptedModel(script=[[call()]])}
    exec(imports, names)
    with pytest.raises(ConnectionError):
        exec(example, names)

    again = "\n".join(
        [
            'with SqliteSaver.from_conn_string("checkpoints.db") as saver:',
            "    middleware = [approval, guard]",
            "    agent = create_agent(model, [charge], middleware=middleware, checkpointer=saver)",
            "    result = agent.invoke(None, config)",
        ]
    )
    with pytest.raises(UnsettledActionError):
        exec(again, names)
    if decision == "did not happen":
        went_through = went_through[: went_through.index("guard.went_through")] + did_not_happen
    exec(went_through, names)
    exec(again, names)

    assert "no reply from the bank" in capsys.readouterr().out
    assert last(names["result"]) == "done"
    assert len(charges) == (1 if decision == "went through" else 2)


def test_the_example_runs_as_written(blocks) -> None:
    charges: list[int] = []

    @tool
    def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        charges.append(cents)
        return "charged"

    names = {"charge": charge, "model": ScriptedModel(script=[[call()]])}
    exec(blocks[0], names)
    exec(blocks[1], names)

    assert charges == [500]
    assert names["guard"].unsettled() == []


def test_the_readme_does_not_promise_what_nobody_can() -> None:
    assert "exactly once" not in README.read_text(encoding="utf-8").lower()
