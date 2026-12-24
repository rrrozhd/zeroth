"""The durable record of who may run what: a small interface and its SQLite form."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

State = Literal["in_flight", "unknown", "done"]
Result = tuple[str, bytes]


class GuardError(RuntimeError):
    """The guard stopped a call, or could not do what it was asked."""


@dataclass(frozen=True, slots=True)
class Action:
    """One attempt at a guarded tool call.

    ``in_flight`` means the tool was handed the call and nobody has seen it end:
    it may be running now, its process may have died, or its run was cancelled.
    ``unknown`` means it ended without a usable success, as ``detail`` explains.
    """

    id: str
    """Names this attempt. A later attempt at the same call has another id."""

    thread_id: str
    tool_call_id: str
    tool: str
    arguments: dict[str, Any]
    state: State
    detail: str | None
    started_at: datetime


class ActionStore(Protocol):
    """What the guard needs from a store. Every method is one atomic step.

    Methods that take an action id leave a record alone and return ``False`` when
    it is no longer in the state they expect, which is how a late worker loses to
    a person's decision. Failures of the store itself raise :class:`GuardError`.
    """

    def claim(self, key: str, action: Action) -> tuple[Action, Result | None] | None:
        """Record ``action`` under ``key``, or return what is already there.

        ``None`` means the caller holds the claim and may run the tool. The claim
        must survive a power cut from that moment on.
        """
        ...

    def update(
        self, action_id: str, state: State, detail: str | None = None, result: Result | None = None
    ) -> bool:
        """Record how an in-flight action went."""
        ...

    def release(self, action_id: str) -> bool:
        """Forget an in-flight action whose tool never got to act."""
        ...

    def find(self, action_id: str) -> tuple[Action, Result | None] | None:
        """Return one attempt and its result, if it has one."""
        ...

    def unsettled(self) -> list[Action]:
        """Return every action that is in flight or unknown, oldest first."""
        ...

    def settle(self, action_id: str, seen: State, by: str, result: Result | None) -> bool:
        """Record a person's decision about an action they saw in state ``seen``.

        With a result the action is done. Without one it is forgotten, so the next
        delivery may claim it. The decision and the name are kept either way.
        """
        ...


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS guard_actions (
        key TEXT PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        thread_id TEXT NOT NULL,
        tool_call_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        arguments TEXT NOT NULL,
        state TEXT NOT NULL,
        detail TEXT,
        result_type TEXT,
        result BLOB,
        started_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS guard_settlements (
        action_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        tool_call_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        seen TEXT NOT NULL,
        decision TEXT NOT NULL,
        "by" TEXT NOT NULL,
        settled_at TEXT NOT NULL
    )""",
)


class SQLiteStore:
    """Claims in one SQLite file, shared by every worker on one machine."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        """Open or create the store at ``path``, which must be a real file."""
        name = os.fspath(path)
        if name in ("", ":memory:") or name.startswith("file:"):
            raise GuardError(f"claims must outlive the process: give a file path, not {name!r}")
        self._path = os.path.abspath(name)
        with self._transaction() as db:
            for statement in _SCHEMA:
                db.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self._path, timeout=30, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                # A claim that a power cut could undo would let the call run again, so
                # sync the directory too (EXTRA) and, on macOS, the drive's own cache.
                db.execute("PRAGMA synchronous = EXTRA")
                db.execute("PRAGMA fullfsync = ON")
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.execute("COMMIT")
        except sqlite3.Error as error:
            raise GuardError(f"cannot use the action store {self._path}: {error}") from error

    def claim(self, key: str, action: Action) -> tuple[Action, Result | None] | None:
        """See :meth:`ActionStore.claim`."""
        with self._transaction() as db:
            claimed = db.execute(
                "INSERT INTO guard_actions (key, id, thread_id, tool_call_id, tool, arguments, "
                "state, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO NOTHING",
                (
                    key,
                    action.id,
                    action.thread_id,
                    action.tool_call_id,
                    action.tool,
                    json.dumps(action.arguments),
                    action.state,
                    action.started_at.isoformat(),
                ),
            ).rowcount
            if claimed:
                return None
            row = db.execute("SELECT * FROM guard_actions WHERE key = ?", (key,)).fetchone()
            return _entry(row)

    def update(
        self, action_id: str, state: State, detail: str | None = None, result: Result | None = None
    ) -> bool:
        """See :meth:`ActionStore.update`."""
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE guard_actions SET state = ?, detail = ?, result_type = ?, result = ? "
                "WHERE id = ? AND state = 'in_flight'",
                (state, detail, *(result or (None, None)), action_id),
            ).rowcount
        return changed == 1

    def release(self, action_id: str) -> bool:
        """See :meth:`ActionStore.release`."""
        with self._transaction() as db:
            changed = db.execute(
                "DELETE FROM guard_actions WHERE id = ? AND state = 'in_flight'", (action_id,)
            ).rowcount
        return changed == 1

    def find(self, action_id: str) -> tuple[Action, Result | None] | None:
        """See :meth:`ActionStore.find`."""
        with self._transaction() as db:
            row = db.execute("SELECT * FROM guard_actions WHERE id = ?", (action_id,)).fetchone()
        return None if row is None else _entry(row)

    def unsettled(self) -> list[Action]:
        """See :meth:`ActionStore.unsettled`."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT * FROM guard_actions WHERE state != 'done' ORDER BY started_at, id"
            ).fetchall()
        return [_entry(row)[0] for row in rows]

    def settle(self, action_id: str, seen: State, by: str, result: Result | None) -> bool:
        """See :meth:`ActionStore.settle`."""
        with self._transaction() as db:
            noted = db.execute(
                "INSERT INTO guard_settlements SELECT id, thread_id, tool_call_id, tool, state, "
                "?, ?, ? FROM guard_actions WHERE id = ? AND state = ?",
                (
                    "went through" if result else "did not happen",
                    by,
                    datetime.now(UTC).isoformat(),
                    action_id,
                    seen,
                ),
            ).rowcount
            if noted != 1:
                return False
            if result is None:
                db.execute("DELETE FROM guard_actions WHERE id = ?", (action_id,))
            else:
                db.execute(
                    "UPDATE guard_actions SET state = 'done', detail = NULL, result_type = ?, "
                    "result = ? WHERE id = ?",
                    (*result, action_id),
                )
        return True


def _entry(row: sqlite3.Row) -> tuple[Action, Result | None]:
    action = Action(
        id=row["id"],
        thread_id=row["thread_id"],
        tool_call_id=row["tool_call_id"],
        tool=row["tool"],
        arguments=json.loads(row["arguments"]),
        state=row["state"],
        detail=row["detail"],
        started_at=datetime.fromisoformat(row["started_at"]),
    )
    result = None if row["result_type"] is None else (row["result_type"], row["result"])
    return action, result
