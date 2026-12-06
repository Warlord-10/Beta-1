"""ThinkingDot — a green dot that blinks while the chat agent is working
(between TurnStart and TurnEnd), blank otherwise."""

from __future__ import annotations

from textual.widgets import Static


class ThinkingDot(Static):
    DEFAULT_CSS = """
    ThinkingDot { width: 2; height: 1; }
    """

    def __init__(self) -> None:
        super().__init__(" ", id="thinking-dot")
        self.busy = False
        self._lit = False

    def on_mount(self) -> None:
        self.set_interval(0.5, self._blink)

    def _blink(self) -> None:
        self._lit = self.busy and not self._lit
        self.update("[#4caf50]●[/]" if self._lit else " ")
