"""A real ``create_agent`` with a scripted model, a fake charge and a guard."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

MODES = ("sync", "async", "async with a sync tool")
THREAD = {"configurable": {"thread_id": "t1"}}
ASK = {"messages": [("user", "charge c1 $5")]}
APPROVE = Command(resume={"decisions": [{"type": "approve"}]})
ARGS = {"customer": "c1", "cents": 500}


def call(call_id: str | None = "call-1", name: str = "charge", **args: Any) -> dict[str, Any]:
    return {"name": name, "args": args or dict(ARGS), "id": call_id}


class ScriptedModel(BaseChatModel):
    """Say the next line of the script, judged only by how many lines are in the history."""

    script: list[list[dict[str, Any]]]

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        said = sum(isinstance(message, AIMessage) for message in messages)
        calls = self.script[said] if said < len(self.script) else []
        reply = AIMessage("" if calls else "done", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=reply)])


class Desk:
    """Everything one test needs: the charges made, the saver, the guard, and a way to run."""

    def __init__(self, folder: Path, mode: str) -> None:
        from zeroth.guard import SQLiteStore, ToolGuard

        self.mode = mode
        self.charges: list[tuple[str, int]] = []
        self.saver = InMemorySaver()
        self.path = folder / "actions.db"
        self.guard = ToolGuard(SQLiteStore(self.path), tools=["charge"])

    def tool(self, after: Callable[[], Any] = lambda: "charged", **options: Any) -> BaseTool:
        """A charge that records its effect first and then does whatever ``after`` does."""

        def charge(customer: str, cents: int) -> Any:
            """Charge a customer."""
            self.charges.append((customer, cents))
            return after()

        async def acharge(customer: str, cents: int) -> Any:
            """Charge a customer."""
            return charge(customer, cents)

        body = {"coroutine": acharge} if self.mode == "async" else {"func": charge}
        return StructuredTool.from_function(**body, name="charge", **options)

    def agent(
        self,
        tool: BaseTool | None = None,
        script: list[list[dict[str, Any]]] | None = None,
        *,
        approval: bool = False,
        outside: tuple[Any, ...] = (),
        inside: tuple[Any, ...] = (),
        guard: Any = None,
        **options: Any,
    ) -> Any:
        ask = [HumanInTheLoopMiddleware(interrupt_on={"charge": True})] if approval else []
        return create_agent(
            ScriptedModel(script=script or [[call()]]),
            [tool or self.tool()],
            middleware=[*ask, *outside, guard or self.guard, *inside],
            checkpointer=self.saver,
            **options,
        )

    def run(self, agent: Any, given: Any, config: dict[str, Any] = THREAD) -> dict[str, Any]:
        if self.mode == "sync":
            return agent.invoke(given, config)
        return asyncio.run(agent.ainvoke(given, config))

    def before_the_tool(self, agent: Any) -> dict[str, Any]:
        """The checkpoint a crashed worker would be resumed from: the tool has not run yet."""
        return next(
            snapshot.config
            for snapshot in agent.get_state_history(THREAD)
            if snapshot.next and set(snapshot.next) == {"tools"}
        )


def last(result: dict[str, Any]) -> str:
    return result["messages"][-1].content


def answers(result: dict[str, Any]) -> list[Any]:
    return [message for message in result["messages"] if message.type == "tool"]
