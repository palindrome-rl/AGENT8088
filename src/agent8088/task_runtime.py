"""Small, restart-safe runtime for work that outlives one model turn."""

from __future__ import annotations

import contextvars
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable


_ACTIVE = contextvars.ContextVar("agent8088_task_runtime", default=None)
# Tasks a worker thread of this process is running now. A task claimed by this
# process (worker_pid is our pid) but missing here belonged to a worker thread
# that died: the process is alive, so the pid alone would call it running forever.
_RUNNING_HERE: set[str] = set()
_SECRET_WORDS = ("key", "token", "secret", "password", "authorization")


def _safe_json(value):
    if isinstance(value, dict):
        return {k: "[redacted]" if any(w in k.lower() for w in _SECRET_WORDS)
                else _safe_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_json(v) for v in value]
    return value


def _now() -> float:
    return time.time()


class TaskStore:
    """SQLite store with atomic checkpoints and an append-only operation ledger."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (
          id TEXT PRIMARY KEY, goal TEXT NOT NULL, workspace TEXT NOT NULL,
          state TEXT NOT NULL, slice_no INTEGER NOT NULL DEFAULT 0,
          messages_json TEXT NOT NULL, last_answer TEXT NOT NULL DEFAULT '',
          error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
          trajectory_json TEXT NOT NULL DEFAULT '{}', worker_pid INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS task_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
          kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS task_operations (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL, tool TEXT NOT NULL,
          args_json TEXT NOT NULL, state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '',
          started_at REAL NOT NULL, finished_at REAL
        );
        CREATE INDEX IF NOT EXISTS task_events_task ON task_events(task_id, id);
        CREATE INDEX IF NOT EXISTS task_operations_task ON task_operations(task_id, started_at);
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}
        if "trajectory_json" not in columns:
            self.db.execute("ALTER TABLE tasks ADD COLUMN trajectory_json TEXT NOT NULL DEFAULT '{}'")
        if "worker_pid" not in columns:
            self.db.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER NOT NULL DEFAULT 0")
        self.db.commit()

    def create(self, goal: str, workspace: str | Path, messages: list[dict]) -> str:
        task_id = uuid.uuid4().hex
        now = _now()
        self.db.execute(
            "INSERT INTO tasks (id, goal, workspace, state, slice_no, messages_json, "
            "last_answer, error, created_at, updated_at, trajectory_json) "
            "VALUES (?, ?, ?, 'queued', 0, ?, '', '', ?, ?, '{}')",
            (task_id, goal, str(workspace), json.dumps(messages), now, now),
        )
        self.event(task_id, "created", {"goal": goal})
        self.db.commit()
        return task_id

    def get(self, task_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None

    def list(self, include_cancelled: bool = False) -> list[dict]:
        """List tasks; keep the CLI's historical cancelled-task default."""
        query = "SELECT * FROM tasks"
        if not include_cancelled:
            query += " WHERE state != 'cancelled'"
        query += " ORDER BY updated_at DESC"
        return [dict(row) for row in self.db.execute(query).fetchall()]

    def resolve(self, task_ref: str) -> dict:
        """Find one task by its full id or the short id shown by `/task list`.

        Ids are hex, so anything else cannot be a prefix of one. Checked rather
        than escaped because `%` and `_` are LIKE wildcards: a ref of `%` made
        every task a match, and `_` matched on length alone.
        """
        task = self.get(task_ref)
        if task:
            return task
        if not task_ref or any(char not in "0123456789abcdefABCDEF" for char in task_ref):
            raise KeyError(task_ref)
        rows = self.db.execute("SELECT * FROM tasks WHERE id LIKE ?", (f"{task_ref}%",)).fetchall()
        if len(rows) != 1:
            raise KeyError(task_ref)
        return dict(rows[0])

    def recent_operations(self, task_id: str, limit: int = 12) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM task_operations WHERE task_id=? ORDER BY started_at DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def cancel(self, task_id: str) -> dict:
        self.db.execute("BEGIN IMMEDIATE")
        task = self.get(task_id)
        if not task:
            self.db.rollback()
            raise KeyError(task_id)
        if task["state"] == "completed":
            self.db.rollback()
            return task
        # Keep an active worker protected from deletion until it has left its
        # current model/tool call and completed its final checkpoint.
        self.db.execute("UPDATE tasks SET state=CASE WHEN state IN ('running','cancelling') "
                        "OR worker_pid!=0 "
                        "THEN 'cancelling' ELSE 'cancelled' END, error='ended by user', "
                        "updated_at=? WHERE id=?", (_now(), task_id))
        active = self.get(task_id)["state"] == "cancelling"
        self.event(task_id, "cancellation_requested" if active else "cancelled", {})
        self.db.commit()
        return self.get(task_id)

    def delete(self, task_id: str) -> bool:
        """Remove a task with its event and operation ledger; False if it is live.

        A running or queued task has a worker checkpointing into these rows, so
        it must be ended first. The state check and delete are one statement.
        """
        self.db.execute("BEGIN IMMEDIATE")
        task = self.get(task_id)
        if (task and task["state"] == "cancelling" and
                not self.process_is_alive(int(task.get("worker_pid") or 0))):
            self.db.execute("UPDATE tasks SET state='cancelled', worker_pid=0, updated_at=? "
                            "WHERE id=? AND state='cancelling' AND worker_pid=?",
                            (_now(), task_id, int(task.get("worker_pid") or 0)))
            self.event(task_id, "cancelled", {})
        cur = self.db.execute(
            "DELETE FROM tasks WHERE id=? AND worker_pid=0 "
            "AND state NOT IN ('running', 'queued', 'cancelling')",
            (task_id,))
        if cur.rowcount:
            self.db.execute("DELETE FROM task_events WHERE task_id=?", (task_id,))
            self.db.execute("DELETE FROM task_operations WHERE task_id=?", (task_id,))
        self.db.commit()
        return bool(cur.rowcount)

    def update(self, task_id: str, **fields) -> None:
        allowed = {"state", "slice_no", "messages_json", "last_answer", "error", "trajectory_json"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        fields["updated_at"] = _now()
        assignments = []
        values = []
        for key, value in fields.items():
            if key == "state":
                assignments.append("state=CASE WHEN state='cancelling' AND ?!='cancelled' "
                                   "THEN state ELSE ? END")
                values.extend((value, value))
            else:
                assignments.append(f"{key}=?")
                values.append(value)
        self.db.execute(f"UPDATE tasks SET {', '.join(assignments)} WHERE id=?",
                        (*values, task_id))
        self.db.commit()

    def claim(self, task_id: str) -> bool:
        """Atomically claim a queued or paused task for exactly one worker."""
        cur = self.db.execute(
            "UPDATE tasks SET state='running', worker_pid=?, updated_at=? "
            "WHERE id=? AND state IN ('queued','paused') AND worker_pid=0",
            (os.getpid(), _now(), task_id))
        self.db.commit()
        return cur.rowcount == 1

    def finish_cancellation(self, task_id: str) -> None:
        cur = self.db.execute("UPDATE tasks SET state='cancelled', worker_pid=0, updated_at=? "
                              "WHERE id=? AND state='cancelling'", (_now(), task_id))
        if cur.rowcount:
            self.event(task_id, "cancelled", {})
        self.db.execute("UPDATE tasks SET worker_pid=0 WHERE id=?", (task_id,))
        self.db.commit()

    @staticmethod
    def process_is_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return ctypes.get_last_error() == 5  # access denied means the process exists
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def worker_is_alive(self, task_id: str) -> bool:
        task = self.get(task_id)
        return bool(task and int(task.get("worker_pid") or 0) and self.worker_alive(task))

    def checkpoint(self, task_id: str, *, messages=None, answer=None, state=None, error=None,
                   trajectory=None):
        task = self.get(task_id)
        if not task:
            raise KeyError(task_id)
        self.update(
            task_id,
            messages_json=json.dumps(messages if messages is not None
                                     else json.loads(task["messages_json"])),
            last_answer=str(answer if answer is not None else task["last_answer"])[-6000:],
            state=state or task["state"],
            error=str(error or ""),
            trajectory_json=json.dumps(trajectory if trajectory is not None
                                       else json.loads(task.get("trajectory_json") or "{}")),
        )

    def event(self, task_id: str, kind: str, payload: dict) -> None:
        self.db.execute(
            "INSERT INTO task_events(task_id,kind,payload_json,created_at) VALUES(?,?,?,?)",
            (task_id, kind, json.dumps(_safe_json(payload), default=str), _now()),
        )

    def start_operation(self, task_id: str, tool: str, args: dict) -> str:
        op_id = uuid.uuid4().hex
        now = _now()
        self.db.execute(
            "INSERT INTO task_operations VALUES(?,?,?,?,?,?,?,NULL)",
            (op_id, task_id, tool, json.dumps(_safe_json(args), default=str),
             "started", "", now),
        )
        self.event(task_id, "operation_intent", {"operation_id": op_id, "tool": tool})
        self.db.commit()
        return op_id

    def finish_operation(self, op_id: str, result: str, state: str = "completed") -> None:
        self.db.execute(
            "UPDATE task_operations SET state=?, result=?, finished_at=? WHERE id=?",
            (state, str(result)[-8000:], _now(), op_id),
        )
        row = self.db.execute("SELECT task_id,tool FROM task_operations WHERE id=?", (op_id,)).fetchone()
        if row:
            self.event(row["task_id"], "operation_result", {
                "operation_id": op_id, "tool": row["tool"], "state": state,
            })
        self.db.commit()

    @classmethod
    def worker_alive(cls, task: dict) -> bool:
        """The worker recorded on a task is still running it."""
        pid = int(task.get("worker_pid") or 0)
        if pid == os.getpid():
            return task["id"] in _RUNNING_HERE
        return cls.process_is_alive(pid)

    def recover_if_stale(self, task: dict) -> dict:
        """A task shown as working whose worker is gone (the process exited or
        its thread died) is made resumable now, so a listing never reports a
        crashed task as running. Returns the task as it is after that."""
        if (task.get("state") in {"running", "queued", "cancelling"}
                and int(task.get("worker_pid") or 0) and not self.worker_alive(task)):
            self.recover(task["id"])
            return self.get(task["id"]) or task
        return task

    def recover(self, task_id: str) -> int:
        """Mark one task interrupted by a process death as resumable."""
        self.db.execute("BEGIN IMMEDIATE")
        task = self.get(task_id)
        if (not task or task["state"] not in {"running", "queued", "cancelling"} or
                (task["state"] == "queued" and not int(task.get("worker_pid") or 0))):
            self.db.rollback()
            return 0
        worker_pid = int(task.get("worker_pid") or 0)
        if self.worker_alive(task):
            self.db.rollback()
            return 0
        cur = self.db.execute(
            "UPDATE task_operations SET state='unknown', finished_at=? "
            "WHERE task_id=? AND state='started'", (_now(), task_id),
        )
        self.db.execute(
            "UPDATE tasks SET state='paused', worker_pid=0, error='process interrupted', updated_at=? "
            "WHERE id=? AND state IN ('running','queued') AND worker_pid=?",
            (_now(), task_id, worker_pid),
        )
        cancelled = self.db.execute(
            "UPDATE tasks SET state='cancelled', worker_pid=0, updated_at=? "
            "WHERE id=? AND state='cancelling' AND worker_pid=?",
            (_now(), task_id, worker_pid),
        )
        if cancelled.rowcount:
            self.event(task_id, "cancelled", {})
        self.db.commit()
        return cur.rowcount

    def close(self):
        self.db.close()


class TaskRuntime:
    def __init__(self, store: TaskStore, task_id: str):
        self.store, self.task_id = store, task_id
        self.messages: list[dict] | None = None
        self.trajectory_state: dict = {}

    def bind(self, messages: list[dict]):
        self.messages = messages

    def before_tool(self, name: str, args: dict) -> str:
        return self.store.start_operation(self.task_id, name, args)

    def after_tool(self, operation_id: str, result: str):
        self.store.finish_operation(operation_id, result,
                                    "blocked" if str(result).startswith("ESCALATION_REQUEST")
                                    else "completed")
        if self.messages is not None:
            self.store.checkpoint(self.task_id, messages=_compact(self.messages))

    @contextmanager
    def active(self):
        token = _ACTIVE.set(self)
        try:
            yield self
        finally:
            _ACTIVE.reset(token)


def current_runtime() -> TaskRuntime | None:
    return _ACTIVE.get()


def _compact(messages: list[dict], keep: int = 10) -> list[dict]:
    if len(messages) <= keep + 2:
        return messages
    return [*messages[:2], {
        "role": "user",
        "content": "Earlier task context was checkpointed; continue from the operation ledger.",
    }, *messages[-keep:]]


def store_path(config_path: str | Path) -> Path:
    config = Path(config_path).expanduser()
    return config.with_name("tasks.db")


def run_task(goal: str, agent: Callable, *, store: TaskStore, workspace: str | Path,
             task_id: str | None = None, max_slices: int = 8, slice_turns: int = 8,
             verify: Callable[[dict, str], bool | tuple[bool, str]] | None = None,
             on_slice: Callable[[dict, str], None] | None = None,
             **agent_kwargs) -> dict:
    """Run bounded model slices, checkpointing after every tool and slice.

    ``verify`` is deliberately explicit: a model's prose is not proof that work exists.
    """
    if not task_id:
        messages = [{"role": "user", "content":
                     "This is a durable task. Work in small, concrete tool steps. "
                     "Checkpointed progress survives a restart. Do not claim completion "
                     "until the requested verification has actually passed. End a verified "
                     "final answer with TASK_COMPLETE; otherwise end it with TASK_PROGRESS.\n\n"
                     + goal}]
        task_id = store.create(goal, workspace, messages)
    # Registered before the claim, so this process never takes its own live
    # worker for a dead one; a second worker of this process already holds it.
    if task_id in _RUNNING_HERE:
        return store.get(task_id)
    _RUNNING_HERE.add(task_id)
    try:
        return _run_task(task_id, agent, store=store, max_slices=max_slices,
                         slice_turns=slice_turns, verify=verify, on_slice=on_slice,
                         agent_kwargs=agent_kwargs)
    finally:
        _RUNNING_HERE.discard(task_id)


def _run_task(task_id, agent, *, store, max_slices, slice_turns, verify, on_slice, agent_kwargs):
    task = store.get(task_id)
    if not task:
        raise KeyError(task_id)
    if task["state"] in {"completed", "cancelled"}:
        return task
    if task["state"] == "cancelling":
        if store.worker_is_alive(task_id):
            return task
        store.recover(task_id)
        return store.get(task_id)
    # Pre-ownership checkpoints migrate with worker_pid=0. Recover a
    # running legacy checkpoint too, rather than silently failing claim().
    if (task["state"] == "running" or
            task["state"] == "queued" and int(task.get("worker_pid") or 0)):
        if store.worker_is_alive(task_id):
            return task
        store.recover(task_id)
    if not store.claim(task_id):
        return store.get(task_id) or task
    task = store.get(task_id)
    # The model API receives its system prompt separately. Drop any stale
    # in-band system messages from an interrupted pre-runtime run.
    messages = [m for m in json.loads(task["messages_json"])
                if m.get("role") != "system"]
    try:
        _run_claimed_task(agent, store, task_id, messages, max_slices=max_slices,
                          slice_turns=slice_turns, verify=verify, on_slice=on_slice,
                          agent_kwargs=agent_kwargs)
    finally:
        store.finish_cancellation(task_id)
    return store.get(task_id)


def _run_claimed_task(agent, store, task_id, messages, *, max_slices, slice_turns,
                      verify, on_slice, agent_kwargs):
    task = store.get(task_id)
    runtime = TaskRuntime(store, task_id)
    try:
        runtime.trajectory_state = json.loads(task.get("trajectory_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        runtime.trajectory_state = {}
    for _ in range(max_slices):
        task = store.get(task_id)
        if task["state"] in {"cancelled", "cancelling"}:
            break
        store.update(task_id, slice_no=int(task["slice_no"]) + 1, error="")
        task = store.get(task_id)
        if on_slice:
            on_slice(task, "running")
        runtime.bind(messages)

        def checkpoint_trajectory(state: dict) -> None:
            snapshot = dict(state)
            runtime.trajectory_state.clear()
            runtime.trajectory_state.update(snapshot)
            store.checkpoint(task_id, messages=_compact(messages), trajectory=runtime.trajectory_state)

        try:
            with runtime.active():
                # A slice already IS the continuation mechanism: run_task
                # re-enters the agent up to max_slices times with the
                # context intact. Letting each slice grow its own turn
                # budget on top of that multiplies instead of extending.
                answer = agent(messages, max_turns=slice_turns,
                               dynamic_turns=False, trajectory_state=runtime.trajectory_state,
                               on_trajectory_state=checkpoint_trajectory, **agent_kwargs)
        except Exception as exc:
            current = store.get(task_id)
            state = "cancelled" if current["state"] == "cancelling" else "paused"
            store.checkpoint(task_id, messages=_compact(messages), state=state, error=str(exc),
                             trajectory=runtime.trajectory_state)
            break
        store.checkpoint(task_id, messages=_compact(messages), answer=answer,
                         trajectory=runtime.trajectory_state)
        task = store.get(task_id)
        if task["state"] in {"cancelled", "cancelling"}:
            break
        if on_slice:
            on_slice(task, "checkpointed")
        if verify:
            try:
                verdict = verify(task, answer)
            except Exception as exc:
                verdict = (False, f"Verifier raised {type(exc).__name__}; inspect the artifacts and retry.")
        else:
            verdict = False
        verified = verdict[0] if isinstance(verdict, tuple) else verdict
        feedback = verdict[1] if isinstance(verdict, tuple) and len(verdict) > 1 else ""
        if verify and verified:
            store.update(task_id, state="completed", error="")
            store.event(task_id, "verified", {})
            break
        if not verify and "TASK_COMPLETE" in str(answer):
            store.update(task_id, state="completed")
            break
        messages = _compact(messages)
        messages.append({"role": "user", "content":
            "Continue this durable task from the checkpoint. Do one concrete next action "
            "with tools. Report TASK_COMPLETE if the task is now fully complete and "
            "verified; otherwise report TASK_PROGRESS. Never claim completion without proof."
            + (f"\nVerifier feedback: {feedback}" if feedback else "")})
        # The worker goes straight on to the next slice, so the task stays
        # "running". It used to be set to "queued" here, and every task showed
        # as waiting to start for most of the time it was working.
        store.checkpoint(task_id, messages=_compact(messages),
                         trajectory=runtime.trajectory_state)
    else:
        store.update(task_id, state="paused")
    task = store.get(task_id)
    if on_slice:
        on_slice(task, task["state"])
    return task
