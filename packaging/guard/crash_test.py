"""Does an approved charge happen twice if the program dies at the wrong moment?

Runs fake $5 charges, each approved by a person, through six setups:
  langgraph      LangChain's own approval step (HumanInTheLoopMiddleware)
  + guard        the same approval step, plus only the Zeroth platform's duplicate guard
  zeroth         the platform's own approval step and its duplicate guard
  zeroth-guard   LangChain's approval step, plus this package
  agent-once     LangChain's approval step, plus agent-once's documented LangGraph decorator
  once, by id    the same, told to tell calls apart by tool-call id instead of by arguments
and four situations: normal, two workers resuming at once, a crash right after the
charge but before progress is saved, and two identical charges approved one by one.
Each charge adds a line to a file. The right number of lines is 1, 1, 1 and 2.

After a crash, a person confirms the charge went through. agent-once has no such step.
It calls a function that looks the charge up instead, once the record is stale, so its
arms wait for that. "done" means the run then finished, "stuck" means it could not.

Build the wheel, then run this file outside the project, so that the wheel is tested and
not the source tree. It takes about ten minutes. From the root of the repository:

uv build --wheel packaging/guard --out-dir dist/guard
uv run --isolated --no-project --python 3.12 --with langchain --with langgraph \
  --with langgraph-checkpoint-sqlite --with opentelemetry-sdk \
  --with "zeroth-platform[langgraph] @ git+https://github.com/rrrozhd/zeroth@f13214f" \
  --with dist/guard/zeroth_guard-0.1.0a1-py3-none-any.whl --with agent-once==0.4.0 \
  packaging/guard/crash_test.py
"""

import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import distribution, version
from importlib.util import find_spec

CFG = {"configurable": {"thread_id": "t1"}}
ARMS = ("langgraph", "+ guard", "zeroth", "zeroth-guard", "agent-once", "once, by id")
CASES = ("normal", "two workers", "crash", "identical")
SLOW = 3  # seconds a slow charge takes
STALE = 10  # seconds after which agent-once may look up a charge that never reported back
TURNS = {"start": 1, "resume": 2, "again": 3}


def child(arm, step, folder, fault):
    """Run one step of one setup in this process."""
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.types import Command

    def effect(customer, cents):
        fd = os.open(f"{folder}/charges.txt", os.O_CREAT | os.O_APPEND | os.O_WRONLY)
        os.write(fd, f"{customer} {cents}\n".encode())
        os.fsync(fd)
        if fault == "crash":
            os.kill(os.getpid(), signal.SIGKILL)
            time.sleep(20)  # nothing may run while the kill lands
        if fault == "slow":
            time.sleep(SLOW)
        return "charged"

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            made = sum(m.type == "tool" for m in messages)
            args = {"customer": "c1", "cents": 500}
            call = {"name": "charge", "args": args, "id": f"call-{made + 1}"}
            done = made == (2 if fault == "identical" else 1)
            reply = AIMessage("done") if done else AIMessage("", tool_calls=[call])
            return ChatResult(generations=[ChatGeneration(message=reply)])

    connection = sqlite3.connect(f"{folder}/checkpoints.db", check_same_thread=False, timeout=30)
    saver = SqliteSaver(connection)
    saver.setup()
    if step == "status":
        print(saver.get_tuple(CFG).checkpoint["channel_values"]["messages"][-1].content or "stuck")
        return

    model, ask = Model(messages=iter([])), {"messages": [("user", "charge c1 $5")]}
    if arm == "zeroth":
        zeroth(step, folder, fault, model, ask, saver, effect)
        return

    from langchain.agents.middleware import HumanInTheLoopMiddleware

    setup = {"langgraph": plain, "+ guard": platform_guard, "zeroth-guard": package_guard}
    tool, middleware, confirm = setup.get(arm, agent_once)(folder, effect, arm)
    approval = HumanInTheLoopMiddleware(interrupt_on={"charge": True})
    graph = create_agent(model, [tool], middleware=[approval, *middleware], checkpointer=saver)
    if step == "confirm":
        confirm()
        graph.invoke(None, CFG)
    elif step == "start":
        graph.invoke(ask, CFG)
    else:
        graph.invoke(Command(resume={"decisions": [{"type": "approve"}]}), CFG)


def plain_tool(effect):
    """Return the charge as an ordinary LangChain tool."""
    from langchain_core.tools import tool

    @tool
    def charge(customer: str, cents: int) -> str:
        """Charge a customer."""
        return effect(customer, cents)

    return charge


def plain(folder, effect, arm):
    """LangChain alone: nobody keeps a record that a person could settle."""
    return plain_tool(effect), [], lambda: None


def package_guard(folder, effect, arm):
    """Set up this package."""
    from zeroth.guard import SQLiteStore, ToolGuard

    guard = ToolGuard(SQLiteStore(f"{folder}/actions.db"), tools=["charge"])

    def confirm():
        [action] = guard.unsettled()
        guard.went_through(action.id, "charged", by="person-1")

    return plain_tool(effect), [guard], confirm


def agent_once(folder, effect, arm):
    """Set up agent-once as its LangGraph page says, with a lookup for crashed calls."""
    from typing import Annotated

    from langchain_core.runnables import RunnableConfig
    from langchain_core.tools import InjectedToolCallId, tool
    from once import NOT_HAPPENED, Once
    from once.integrations.langchain import once_tool

    once = Once(f"{folder}/once.db", stale_after=STALE)

    def look_up(key, args):
        return "charged" if os.path.exists(f"{folder}/charges.txt") else NOT_HAPPENED

    if arm == "agent-once":

        @tool
        @once_tool(once, name="charge", verify=look_up)
        def charge(customer: str, cents: int, config: RunnableConfig) -> str:
            """Charge a customer."""
            return effect(customer, cents)

    else:

        @tool
        @once_tool(once, name="charge", verify=look_up, key=lambda args: args["call_id"])
        def charge(
            customer: str,
            cents: int,
            call_id: Annotated[str, InjectedToolCallId],
            config: RunnableConfig,
        ) -> str:
            """Charge a customer."""
            return effect(customer, cents)

    def confirm():
        for record in once.records():
            time.sleep(max(0, STALE + 0.1 - record.age()))

    return charge, [], confirm


def platform(folder, step, approvals=None):
    """Return the platform's middleware and its record of actions."""
    from zeroth.integrations.langgraph import (
        SideEffectClass,
        SQLiteActionExecutionRepository,
        ToolDecision,
        ToolDecisionKind,
        ToolGovernanceContext,
        ZerothMiddleware,
    )

    class Policy:
        def decide(self, action, context):
            number = int(action.tool_call_id.removeprefix("call-"))
            if approvals is not None and TURNS.get(step, 9) <= number:
                return ToolDecision(
                    ToolDecisionKind.REQUIRE_APPROVAL,
                    "policy_violation",
                    approval_ref=f"ap-{number}",
                )
            return ToolDecision(ToolDecisionKind.ALLOW, "unknown_error")

    actions = SQLiteActionExecutionRepository(f"{folder}/actions.db")
    middleware = ZerothMiddleware(
        context=ToolGovernanceContext(
            tenant_id="t", principal_id="p", run_id="r1", thread_id="t1"
        ),
        client=Policy(),
        side_effect=lambda _: SideEffectClass.SIDE_EFFECTING,
        approval_lifecycle=approvals,
        action_lifecycle=actions,
    )

    def confirm():
        key = actions.records()[0].action_key
        actions.reconcile_completed(key, "charged", operator_ref="person-1")

    return middleware, confirm


def platform_guard(folder, effect, arm):
    """Set up the platform's duplicate guard without its approvals."""
    middleware, confirm = platform(folder, "")
    return plain_tool(effect), [middleware], confirm


def zeroth(step, folder, fault, model, ask, saver, effect):
    """Run one step with the platform's own approvals."""
    from langchain.agents import create_agent

    from zeroth.integrations.langgraph import (
        ApprovalCoordinator,
        ApprovalDecision,
        ApprovalResolution,
        SQLiteApprovalRepository,
        govern_graph,
    )

    approvals = SQLiteApprovalRepository(f"{folder}/approvals.db")
    middleware, confirm = platform(folder, step, approvals)
    graph = govern_graph(
        create_agent(model, [plain_tool(effect)], middleware=[middleware], checkpointer=saver)
    )
    desk = ApprovalCoordinator(approvals)
    if step == "start":
        graph.invoke(ask, CFG)
    elif step == "confirm":
        confirm()
        graph.invoke(None, CFG)
    else:
        desk.resume(
            f"ap-{TURNS[step] - 1}",
            graph,
            owner=f"w{os.getpid()}",
            config=CFG,
            durable_checkpointer=saver,
        )
    if step == "start" or (step == "resume" and fault == "identical"):
        approval = f"ap-{TURNS[step]}"
        desk.confirm_checkpoint(approval, graph, config=CFG, durable_checkpointer=saver)
        approvals.decide(ApprovalResolution(approval, ApprovalDecision.APPROVE))


def run(arm, step, folder, fault="", notes=None):
    """Run one step in a process of its own and note the error it ended with."""
    command = [sys.executable, __file__, arm, step, folder, fault]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if notes is not None and result.returncode:
        errors = [line for line in result.stderr.splitlines() if re.match(r"[\w.]+: ", line)]
        text = re.sub(r"[0-9a-f]{12,}", "<id>", (errors or ["no message"])[-1])
        notes.add(f"{arm}, {step}: {text[:170]}")
    return result


def trial(arm, case, notes):
    """Play one situation through and return the charges made and how the run ended."""
    with tempfile.TemporaryDirectory() as folder:
        twice = "identical" if case == "identical" else ""
        first = run(arm, "start", folder, twice)
        if first.returncode or os.path.exists(f"{folder}/charges.txt"):
            sys.exit(f"{arm}: setup failed\n{first.stderr[-800:]}")
        if case == "normal":
            run(arm, "resume", folder, "", notes)
        elif case == "two workers":
            with ThreadPoolExecutor() as pool:
                a = pool.submit(run, arm, "resume", folder, "slow", notes)
                time.sleep(1)
                run(arm, "resume", folder, "slow", notes)
                a.result()
        elif case == "crash":
            killed = run(arm, "resume", folder, "crash")
            assert killed.returncode == -signal.SIGKILL, killed.stderr[-800:]
            run(arm, "resume", folder, "", notes)
            run(arm, "confirm", folder, "", notes)
        else:
            run(arm, "resume", folder, twice, notes)
            run(arm, "again", folder, twice, notes)
        with open(f"{folder}/charges.txt") as ledger:
            charges = sum(1 for _ in ledger)
        return f"{charges} {run(arm, 'status', folder).stdout.strip()}"


def main():
    """Check that the wheel is what will be tested, then print the table."""
    installed = os.path.realpath(distribution("zeroth-guard").locate_file("zeroth/guard"))
    imported = os.path.realpath(os.path.dirname(find_spec("zeroth.guard").origin))
    if installed != imported or "site-packages" not in imported:
        sys.exit(f"zeroth.guard would come from {imported}, not from an installed wheel")
    names = ("langgraph", "langchain", "zeroth-platform", "zeroth-guard", "agent-once")
    print(" | ".join(f"{name} {version(name)}" for name in names))
    print("5 tries each, charges made and how the run ended")
    notes = set()
    for arm in ARMS:
        for case in CASES:
            with ThreadPoolExecutor(5) as pool:
                seen = Counter(pool.map(lambda _, a=arm, c=case: trial(a, c, notes), range(5)))
            ended = ", ".join(f"{k} (x{n})" for k, n in seen.items())
            print(f"{arm:12} {case:12} {ended}", flush=True)
    print("\nerrors seen:", *sorted(notes), sep="\n  ")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        child(*sys.argv[1:])
    else:
        main()
