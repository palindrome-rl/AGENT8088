"""/transcript and /show: read back the conversation and any tool call in full.

agent8088 prints into the terminal's own scrollback, so scrolling was left to the terminal and a tool call's output
was only ever shown cut short, with no way to open it. Two commands cover that without taking over the screen:

- /transcript opens the whole conversation in a full-screen viewer: PgUp/PgDn, Home/End, arrow keys, / or Ctrl+F to
  search (n for the next match), q or Esc to close. Without a terminal it prints the text instead.
- /show lists the recent tool calls with numbers; /show N (or /show last) prints that call's arguments and its whole
  result, not the clipped preview.

The text is built from data only; nothing here runs a tool or calls the model.
"""

from __future__ import annotations

import json
from collections import deque

MAX_CALLS_KEPT = 200
TOOL_RESULT_PREFIX = "Tool result ("


class ToolLog:
    """The tool calls of this session, in order, each with its full arguments and full result."""

    def __init__(self, limit: int = MAX_CALLS_KEPT):
        self._calls: deque = deque(maxlen=limit)
        self._count = 0

    def called(self, name: str, arguments) -> None:
        self._count += 1
        self._calls.append({"n": self._count, "name": str(name), "arguments": arguments, "result": None})

    def finished(self, name: str, result) -> None:
        """Attach a result to the oldest call of that tool still waiting for one; results for anything else
        (a harness notice) are ignored."""
        for call in self._calls:
            if call["name"] == name and call["result"] is None:
                call["result"] = "" if result is None else str(result)
                return

    def recent(self, count: int = 15) -> list[dict]:
        return list(self._calls)[-count:]

    def get(self, number: int) -> dict | None:
        for call in self._calls:
            if call["n"] == number:
                return call
        return None

    def last(self) -> dict | None:
        return self._calls[-1] if self._calls else None

    def clear(self) -> None:
        self._calls.clear()
        self._count = 0


def format_arguments(arguments) -> str:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return arguments
    if isinstance(arguments, dict):
        lines = []
        for key, value in arguments.items():
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            if "\n" in text:
                lines.append(f"{key}:\n{_indent(text)}")
            else:
                lines.append(f"{key}: {text}")
        return "\n".join(lines)
    return "" if arguments is None else json.dumps(arguments, ensure_ascii=False)


def call_text(call: dict) -> str:
    """One tool call in full: name, every argument, the whole result."""
    result = call.get("result")
    parts = [f"#{call['n']} {call['name']}", "arguments:", _indent(format_arguments(call.get("arguments")) or "(none)"),
             "result:", _indent(result if result is not None else "(no result yet: still running, or it was stopped)")]
    return "\n".join(parts)


def _content_text(content) -> str:
    if isinstance(content, list):   # multimodal: text parts plus images
        return " ".join(part.get("text", "") if part.get("type") == "text" else "<image>"
                        for part in content if isinstance(part, dict))
    return str(content or "")


def transcript_text(messages: list[dict]) -> str:
    """The whole conversation as plain text, every message in full."""
    blocks = []
    for message in messages:
        role = message.get("role", "")
        text = _content_text(message.get("content"))
        if role == "user" and text.startswith(TOOL_RESULT_PREFIX):
            head, _, body = text.partition("\n")
            blocks.append(f"── {head.rstrip(':')} ──\n{body}")
        elif role == "user":
            blocks.append(f"── you ──\n{text}")
        elif role == "assistant":
            calls = message.get("tool_calls") or []
            names = ", ".join(str((c.get("function") or {}).get("name", "")) for c in calls if isinstance(c, dict))
            blocks.append("── agent ──\n" + text + (f"\n(tool calls: {names})" if names else ""))
        elif role == "system":
            blocks.append(f"── harness ──\n{text}")
        else:
            blocks.append(f"── {role} ──\n{text}")
    return "\n\n".join(blocks)


def _indent(text: str) -> str:
    return "\n".join("    " + line for line in str(text).splitlines()) if text else "    "


def page(text: str, title: str = "transcript") -> bool:
    """Show the text in a full-screen, read-only viewer; False when no viewer can run (no terminal or no
    prompt_toolkit), so the caller prints the text instead."""
    try:
        from prompt_toolkit.application import Application
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.document import Document
        from prompt_toolkit.filters import has_focus
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout, Window
        from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
        from prompt_toolkit.layout.processors import HighlightSearchProcessor
        from prompt_toolkit.search import start_search
        from prompt_toolkit.widgets import SearchToolbar
    except ImportError:
        return False

    search = SearchToolbar()
    buffer = Buffer(document=Document(text, 0), read_only=True)
    control = BufferControl(buffer=buffer, search_buffer_control=search.control,
                            input_processors=[HighlightSearchProcessor()])
    body = Window(control, wrap_lines=True)
    # Plain letter keys act only while reading, never while a search is being typed.
    reading = has_focus(body)
    help_line = f" {title} · PgUp/PgDn, Home/End, arrows · / search, n next, N previous · q or Esc closes"
    keys = KeyBindings()

    def _move(lines: int) -> None:
        doc = buffer.document
        row = max(0, min(doc.line_count - 1, doc.cursor_position_row + lines))
        buffer.cursor_position = doc.translate_row_col_to_index(row, 0)

    def _page_rows() -> int:
        info = body.render_info
        return max(1, (info.window_height if info else 20) - 1)

    @keys.add("q", filter=reading)
    @keys.add("escape", filter=reading, eager=True)
    def _quit(event):
        event.app.exit()

    @keys.add("pageup", filter=reading)
    def _page_up(event):
        _move(-_page_rows())

    @keys.add("pagedown", filter=reading)
    @keys.add(" ", filter=reading)
    def _page_down(event):
        _move(_page_rows())

    @keys.add("home", filter=reading)
    @keys.add("g", filter=reading)
    def _top(event):
        buffer.cursor_position = 0

    @keys.add("end", filter=reading)
    @keys.add("G", filter=reading)
    def _bottom(event):
        buffer.cursor_position = len(buffer.text)

    @keys.add("up", filter=reading)
    def _up(event):
        _move(-1)

    @keys.add("down", filter=reading)
    def _down(event):
        _move(1)

    @keys.add("/", filter=reading)
    @keys.add("c-f", filter=reading)
    def _search(event):
        # start_search links the search bar to the text, so Enter jumps to the match and gives focus back,
        # and Esc or Ctrl+C cancels the search (both handled by prompt_toolkit's own search keys).
        start_search(control)

    @keys.add("n", filter=reading)
    def _next(event):
        buffer.apply_search(event.app.current_search_state, include_current_position=False, count=1)

    @keys.add("N", filter=reading)
    def _previous(event):
        buffer.apply_search(~event.app.current_search_state, include_current_position=False, count=1)

    layout = Layout(HSplit([body, search, Window(FormattedTextControl(help_line), height=1, style="reverse")]),
                    focused_element=body)
    try:
        Application(layout=layout, key_bindings=keys, full_screen=True, mouse_support=True).run()
    except Exception:  # noqa: BLE001 -- no usable terminal: the caller prints instead
        return False
    return True
