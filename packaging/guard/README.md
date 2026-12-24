# zeroth-guard

A LangChain middleware for tools with side effects. An approved call is never silently
repeated, and it is flagged when its outcome is unknown.

LangChain can pause an agent so that a person approves a charge before it runs. The
approval covers one charge, but the run can deliver it twice: two workers resume the same
thread, or the process dies after the charge and before the checkpoint is saved. In both
cases the charge is made again, and nobody is asked.

`ToolGuard` writes a claim to a file before the tool runs. A second delivery of the same
call gets the stored result. If the first one never reported back, the second is stopped,
and a person says what happened. It is middleware, so it needs no change to any tool,
including tools you did not write.

## Install

This is an alpha, and it is not on PyPI. Install it from its branch:

```bash
pip install "zeroth-guard @ git+https://github.com/rrrozhd/zeroth@feat/guard-package#subdirectory=packaging/guard"
```

It needs Python 3.12, LangChain 1.0.3 and LangGraph 1.0.2, or later, and nothing else. It
does not install the Zeroth platform. The example also uses `langgraph-checkpoint-sqlite`.

## Use

```python
guard = ToolGuard(SQLiteStore("actions.db"), tools=["charge"])  # the ones with side effects
approval = HumanInTheLoopMiddleware(interrupt_on={"charge": True})
config = {"configurable": {"thread_id": "order-42"}}

with SqliteSaver.from_conn_string("checkpoints.db") as saver:
    agent = create_agent(model, [charge], middleware=[approval, guard], checkpointer=saver)
    agent.invoke({"messages": [("user", "Charge c1 $5")]}, config)
    # A person looks at the call and approves it.
    agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config)
```

The imports are:

```python
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from zeroth.guard import SQLiteStore, ToolGuard
```

Put the guard **last**. LangChain nests the first middleware outermost, so anything after
the guard could change the call where the guard cannot see it. Tools you do not name pass
through untouched. Sync and async agents both work.

A call is recognised by thread id, tool-call id, tool name and arguments. If the thread id
or the tool-call id is missing, the call is refused with an error.

## When the outcome is unknown

The guard treats these as unknown, and stops repeats until a person settles them:

| What happened | State |
| --- | --- |
| The process died, or the run was cancelled, while the tool was running | `in_flight` |
| The tool raised an exception or timed out | `unknown` |
| The tool answered with an error message, which may hide a timeout | `unknown` |
| The tool returned something that cannot be stored | `unknown` |

An error message still reaches the model, and the run goes on. The action only stays on the
list, because the guard cannot tell "card declined" from "no reply".

Two things are not attempts, and block nothing: arguments that LangChain refused before the
tool started, and an `interrupt()` inside the tool.

A repeat raises `UnsettledActionError`. Look at the outside service, then record what you
found, from any process that can open the same file:

```python
for action in guard.unsettled():
    print(action.id, action.state, action.tool, action.arguments, action.detail)

guard.went_through(action.id, "charged, receipt 7", by="ana")  # the run gets this result
```

or, if there was no charge:

```python
guard.did_not_happen(action.id, by="ana")  # the next delivery runs the tool
```

Then `agent.invoke(None, config)` lets the run finish. The decision and the name are kept in
the file. If a request timed out, give it time to arrive before you say that it did not happen.

**An `in_flight` action may still be running.** The list also shows calls that are running
normally. If you check the bank, see no charge and say so while the first worker is about to
make it, the next delivery makes another. So `did_not_happen` refuses an `in_flight` action
unless you also pass `worker_stopped=True`. Pass it only when that process is gone. A run
that was only cancelled may have left a thread behind that still finishes the call.
`went_through` needs no such care, because it runs nothing.

A worker that finishes late cannot replace a person's decision. After `went_through`, its run
continues with the result the person recorded. After `did_not_happen`, it raises an error
saying that the action may have happened twice.

## Measured

Fake $5 charges, each approved by a person. The table shows how many were made. Five tries
each, and all five agreed. After a crash, a person confirmed that the charge went through.

| Setup | Normal | Two workers at once | Crash after the charge | Two identical charges, both approved |
| --- | --- | --- | --- | --- |
| *Right answer* | *1* | *1* | *1* | *2* |
| LangChain's approval step alone | 1 | **2** | **2** | 2 |
| with `zeroth-guard` | 1 | 1 | 1 | 2 |
| with the Zeroth platform's duplicate guard | 1 | 1 | 1 | 2 |
| Zeroth platform, with its own approval step | 1 | 1 | 1, but the run stays stuck | 2 |
| with `agent-once`, as its LangGraph page shows | 1 | 1 | 1 | **1** |
| with `agent-once`, keyed by tool-call id | 1 | 1 | 1 | 2 |

Measured on 2026-12-24 on Linux with Python 3.12, LangGraph 1.3.6, LangChain 1.7.1,
`zeroth-platform` 0.25.9.11.1, `zeroth-guard` 0.1.0a1 and `agent-once` 0.4.0. On macOS the rows
without `agent-once` came out the same; its two rows were not run there. To repeat it, run this in
the root of the repository. It takes about ten minutes.

```bash
uv build --wheel packaging/guard --out-dir dist/guard
```

```bash
uv run --isolated --no-project --python 3.12 --with langchain --with langgraph \
  --with langgraph-checkpoint-sqlite --with opentelemetry-sdk \
  --with "zeroth-platform[langgraph] @ git+https://github.com/rrrozhd/zeroth@f13214f" \
  --with dist/guard/zeroth_guard-0.1.0a1-py3-none-any.whl --with agent-once==0.4.0 \
  packaging/guard/crash_test.py
```

### agent-once

[agent-once](https://github.com/frogscooper/once) solves the same problem, and does more in
several ways. It has a Postgres store, a command line, and adapters for other frameworks. Give it
a function that looks a call up at the service, and it settles a crash without a person, as it
did in this test. It can also recognise a call that the model asks for again in slightly
different words.

It differs in two ways. In LangChain you decorate each tool, so a tool you did not write needs a
wrapper, or its MCP proxy if the tool comes from an MCP server. And by default the same tool with
the same arguments in one thread is the same call, so a second charge that a person approved is
answered with the first one's receipt. Give it a `key=` that uses the tool-call id to change
that, as the last row does.

## Limits

- **A new tool-call id is a new call.** If the model sees an error and tries again, it asks
  with a new id, and the guard lets that through. Your approval step is what stops it. The
  same holds for changed arguments: if two people answer one request at the same time, and one
  approves while the other edits, both versions run.
- **Tool-call ids must be unique in a thread.** If the model uses an id again for the same tool
  and arguments, the guard stops with an error, because it cannot tell this from a repeat. If
  the first use is no longer in the conversation, for example after a summary, the guard takes
  the new call for a repeat and returns the first result.
- **Without an approval step, use `durability="sync"`.** By default, LangGraph saves the
  model's request while the tool is already running. After a crash in that moment the model is
  asked again, and its new request has a new id. An approval step closes this gap, because the
  request is saved before anyone sees it.
- **SQLite means one machine.** Every worker must open the same local file. Do not put it on a
  network drive, or on a container's disk that disappears on restart. A store for several
  machines does not exist yet.
- **It does not make the outside service idempotent.** It cannot tell you whether the bank made
  the charge. If the service takes an idempotency key, send one as well.
- **It sees only calls the agent makes.** A tool that calls another tool in its own code, and
  tools that run at the model provider, do not pass through middleware.
- **Code before an `interrupt()` inside a tool runs again on resume.** That is how LangGraph
  resumes. Keep the side effect after the last `interrupt()`.
- **A recorded result is text or a `ToolMessage`.** If the tool returns a `Command` that updates
  other state, make those updates yourself with `agent.update_state`.
- **Arguments and results are stored as they are**, like in a checkpoint, and finished actions
  are never deleted. Protect the file like your checkpoints, and keep it for as long as a
  thread can be resumed: without it, an old call would run again.
