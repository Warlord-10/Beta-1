"""Planner tab — a live log of the planner's runs: its thoughts, replies,
tool calls and tool results, oldest first."""

from __future__ import annotations

from datetime import datetime

from rich.rule import Rule
from rich.text import Text
from textual.widgets import RichLog

# kind → (prefix, style)
_STYLES = {
    "thought": ("💭 ", "italic #9e9e9e"),
    "text": ("🧠 ", ""),
    "tool": ("🔧 ", "#1e90ff"),
    "result": ("   ↳ ", "dim"),
    "done": ("✅ ", "bold #4caf50"),
    "error": ("❌ ", "bold #f44336"),
}
_MAX_RESULT = 400  # tool output is long; the log only needs a peek


class PlannerPane(RichLog):
    DEFAULT_CSS = """
    PlannerPane { height: 1fr; padding: 0 1; }
    """

    def __init__(self) -> None:
        super().__init__(id="planner-log", wrap=True, markup=False)
        self._empty = True

    def on_mount(self) -> None:
        self.write(Text("No planner task yet. Delegated tasks show up here.", style="dim"))

    def add(self, kind: str, text: str) -> None:
        if kind == "task":
            if self._empty:  # drop the placeholder
                self.clear()
                self._empty = False
            self.write(Rule(f"📋 {datetime.now():%H:%M}", style="#1e90ff"))
            self.write(Text(text.strip(), style="bold cyan"))
            return
        if kind == "result" and len(text) > _MAX_RESULT:
            text = text[:_MAX_RESULT] + "…"
        prefix, style = _STYLES.get(kind, ("• ", ""))
        self.write(Text(prefix + text.strip(), style=style))
