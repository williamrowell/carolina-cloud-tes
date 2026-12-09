"""SQLite storage for tasks, their VMs, and everything Carolina Cloud reports about them."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TERMINAL = {"COMPLETE", "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELED", "PREEMPTED"}
# where a task's log says which outputs are links to inputs, for the miniwdl plugin
LINKED_INPUTS = "_linked_inputs"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL,
  cancel INTEGER NOT NULL DEFAULT 0,
  request TEXT NOT NULL,
  log TEXT NOT NULL DEFAULT '{}',
  created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vms (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  name TEXT NOT NULL UNIQUE,
  stage TEXT NOT NULL,
  size TEXT NOT NULL,
  ssh TEXT,
  created REAL
);
CREATE TABLE IF NOT EXISTS metadata (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  time TEXT NOT NULL,
  kind TEXT NOT NULL,
  data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS metadata_task ON metadata(task_id);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
"""


# raise this when the server can no longer follow tasks started by the version before
VERSION = 1


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    def __init__(self, path: Path):
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def _run(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # tasks

    def add_task(self, task_id: str, request: dict[str, Any]) -> None:
        self._run(
            "INSERT INTO tasks (id, state, request, created) VALUES (?, 'QUEUED', ?, ?)",
            task_id,
            json.dumps(request),
            now(),
        )

    @staticmethod
    def _task(row: sqlite3.Row) -> dict[str, Any]:
        task = dict(row)
        for key in ("request", "log"):
            if key in task:
                task[key] = json.loads(task[key])
        return task

    def task(self, task_id: str) -> dict[str, Any] | None:
        rows = self._run("SELECT * FROM tasks WHERE id = ?", task_id)
        return self._task(rows[0]) if rows else None

    def list_tasks(
        self,
        *,
        tags: list[tuple[str, str]] = (),  # type: ignore[assignment]
        state: str | None = None,
        name_prefix: str | None = None,
        before: int | None = None,
        limit: int = 256,
    ) -> list[dict[str, Any]]:
        """Newest first. `before` is the `seq` of the last task on the previous page."""
        where, args = ["1"], []
        if before is not None:
            where.append("seq < ?")
            args.append(before)
        if state:
            where.append("state = ?")
            args.append(state)
        if name_prefix:
            where.append("substr(json_extract(request, '$.name'), 1, ?) = ?")
            args += [len(name_prefix), name_prefix]
        for key, value in tags:
            # an empty value matches any value, as TES specifies
            where.append(
                "EXISTS (SELECT 1 FROM json_each(request, '$.tags') t"
                " WHERE t.key = ? AND (? = '' OR t.value = ?))"
            )
            args += [key, value, value]
        sql = f"SELECT * FROM tasks WHERE {' AND '.join(where)} ORDER BY seq DESC LIMIT ?"
        return [self._task(r) for r in self._run(sql, *args, limit)]

    def unfinished(self) -> list[str]:
        marks = ",".join("?" * len(TERMINAL))
        sql = f"SELECT id FROM tasks WHERE state NOT IN ({marks}) ORDER BY seq"
        return [r["id"] for r in self._run(sql, *TERMINAL)]

    def set_state(self, task_id: str, state: str, log: dict[str, Any] | None = None) -> None:
        """Change the state and log together. A finished task never changes again."""
        marks = ",".join("?" * len(TERMINAL))
        self._run(
            "UPDATE tasks SET state = ?, log = COALESCE(?, log)"
            f" WHERE id = ? AND state NOT IN ({marks})",
            state,
            None if log is None else json.dumps(log),
            task_id,
            *TERMINAL,
        )

    def request_cancel(self, task_id: str) -> None:
        self._run("UPDATE tasks SET cancel = 1 WHERE id = ?", task_id)

    # VMs

    def add_vm(self, task_id: str, name: str, size: dict[str, int]) -> None:
        self._run(
            "INSERT INTO vms (task_id, name, stage, size) VALUES (?, ?, 'new', ?)",
            task_id,
            name,
            json.dumps(size),
        )

    def vm(self, task_id: str) -> dict[str, Any] | None:
        rows = self._run("SELECT * FROM vms WHERE task_id = ?", task_id)
        if not rows:
            return None
        return {**dict(rows[0]), "size": json.loads(rows[0]["size"])}

    def update_vm(self, task_id: str, **values: Any) -> None:
        names = ", ".join(f"{k} = ?" for k in values)
        self._run(f"UPDATE vms SET {names} WHERE task_id = ?", *values.values(), task_id)

    def upgrade(self) -> list[str]:
        """Mark the database as ours, unless an older version left tasks that we can't follow.

        Returns the IDs of those tasks.
        """
        if self._run("PRAGMA user_version")[0][0] >= VERSION:
            return []
        started = [v["task_id"] for v in self.live_vms() if v["stage"] in ("setup", "started")]
        unfinished = set(self.unfinished())
        old = [t for t in started if t in unfinished and "_final" not in self.task(t)["log"]]
        if not old:
            self._run(f"PRAGMA user_version = {VERSION}")
        return old

    def live_vms(self) -> list[dict[str, Any]]:
        rows = self._run("SELECT task_id FROM vms WHERE stage != 'gone'")
        return [vm for r in rows if (vm := self.vm(r["task_id"]))]

    # metadata

    def record(self, task_id: str | None, kind: str, data: Any) -> None:
        self._run(
            "INSERT INTO metadata (task_id, time, kind, data) VALUES (?, ?, ?, ?)",
            task_id,
            now(),
            kind,
            json.dumps(data),
        )

    def metadata(self, task_id: str | None) -> list[dict[str, Any]]:
        rows = self._run("SELECT * FROM metadata WHERE task_id IS ? ORDER BY seq", task_id)
        return [{"time": r["time"], "kind": r["kind"], "data": json.loads(r["data"])} for r in rows]

    def pricing_at(self, time: str) -> Any:
        """The price list in effect at `time`, or the first one saved after it."""
        saved = [m for m in self.metadata(None) if m["kind"] == "pricing"]
        before = [m for m in saved if m["time"] <= time]
        return before[-1] if before else saved[0] if saved else None
