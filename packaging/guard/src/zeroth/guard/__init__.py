"""A LangChain middleware that never silently repeats an approved tool call.

``ToolGuard`` writes a claim to a durable store before a named tool runs. A
second delivery of the same call gets the stored result, or an error if nobody
knows how the first one ended. A person then settles it, and the run finishes.

    guard = ToolGuard(SQLiteStore("/var/lib/app/actions.db"), tools=["charge"])
    agent = create_agent(model, tools, middleware=[approval, guard], checkpointer=saver)

**Where this comes from.** The claim, the unknown outcome and the settling by a
named person are the ideas of ``zeroth.integrations.langgraph._action_lifecycle``
in the Zeroth platform, rewritten to depend on nothing but LangChain and
LangGraph. For now both copies exist. This one differs in these ways:

* It keys a call by thread id, tool-call id, tool name and arguments. The
  platform also uses its tenant, principal, run and tool fingerprint.
* It keeps LangGraph's own objects, so a ``ToolMessage`` or ``Command`` comes
  back as itself. The platform stores the JSON a tool returned.
* An action left in flight by a crash can be settled at once. The platform
  needs a second delivery to turn it into an unknown one first.
* It tells refused arguments and an ``interrupt()`` inside a tool, which are not
  attempts, from failures, which are.
* It has no policy, approval or audit of its own.
"""

from zeroth.guard._middleware import ToolGuard, UnsettledActionError
from zeroth.guard._store import Action, GuardError, SQLiteStore

__all__ = ["Action", "GuardError", "SQLiteStore", "ToolGuard", "UnsettledActionError"]
