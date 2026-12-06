"""Keys typed while the agent is working: kept, not thrown away.

The run's key watcher used to read and discard every key except ESC, so nothing could be typed while a task was being
worked on. Now the keys build up a line here:

- Enter queues the line; queued lines run, in order, after the current task finishes.
- Ctrl+X then Ctrl+S sends the line now: the current task stops at its next safe point (as with ESC) and the line runs
  next.
- Backspace deletes, Ctrl+U clears the line being typed.
- ESC still stops the task. Nothing typed is lost: what was queued or half-typed comes back in the next prompt to
  edit or send, and nothing runs by itself after an ESC.

Pure state with a lock, no terminal handling, so it can be tested without a console.
"""

from __future__ import annotations

import threading

MAX_LINE_CHARS = 4000
MAX_QUEUED_LINES = 20

CTRL_U = "\x15"
CTRL_X = "\x18"
CTRL_S = "\x13"
BACKSPACES = ("\x08", "\x7f")
ENTERS = ("\r", "\n")

SEND_NOW = "send_now"


class TypeAhead:
    def __init__(self):
        self._lock = threading.Lock()
        self._partial: list[str] = []
        self._queued: list[str] = []
        self._after_ctrl_x = False

    def feed(self, ch: str) -> str | None:
        """Take one typed character. Returns SEND_NOW when the current task should stop so a line can run now."""
        with self._lock:
            if self._after_ctrl_x:
                self._after_ctrl_x = False
                if ch == CTRL_S:
                    line = "".join(self._partial).strip()
                    self._partial.clear()
                    if line:
                        self._queued.insert(0, line)
                    if self._queued:
                        return SEND_NOW
                    return None
            if ch == CTRL_X:
                self._after_ctrl_x = True
            elif ch in ENTERS:
                line = "".join(self._partial).strip()
                self._partial.clear()
                if line and len(self._queued) < MAX_QUEUED_LINES:
                    self._queued.append(line)
            elif ch in BACKSPACES:
                if self._partial:
                    self._partial.pop()
            elif ch == CTRL_U:
                self._partial.clear()
            elif ch.isprintable() and len(self._partial) < MAX_LINE_CHARS:
                self._partial.append(ch)
            return None

    def pop_line(self) -> str:
        """The next queued line to run, or ""."""
        with self._lock:
            return self._queued.pop(0) if self._queued else ""

    def take_partial(self) -> str:
        """The half-typed line, for the next prompt to start with; it is cleared here."""
        with self._lock:
            text = "".join(self._partial)
            self._partial.clear()
            self._after_ctrl_x = False
            return text

    def recall_all(self) -> str:
        """After an ESC: everything queued plus the half-typed line, as one line to edit, and nothing left queued."""
        with self._lock:
            parts = [*self._queued, "".join(self._partial).strip()]
            self._queued.clear()
            self._partial.clear()
            self._after_ctrl_x = False
            return " ".join(part for part in parts if part)

    def has_queued(self) -> bool:
        with self._lock:
            return bool(self._queued)

    def status(self) -> str:
        """One line for the status area while a task runs, or "" when nothing has been typed."""
        with self._lock:
            partial = "".join(self._partial)
            queued = list(self._queued)
        if not partial and not queued:
            return ""
        bits = []
        if queued:
            bits.append(f"{len(queued)} queued (next: {_short(queued[0])})")
        if partial:
            bits.append(f"typing: {_short(partial, tail=True)}")
        return " · ".join(bits) + " · enter queues · ctrl+x ctrl+s sends now"

    def clear(self) -> None:
        with self._lock:
            self._partial.clear()
            self._queued.clear()
            self._after_ctrl_x = False


def _short(text: str, limit: int = 40, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):] if tail else text[:limit - 1] + "…"
