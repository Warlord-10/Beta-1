"""TUI tab panes."""

from .costs import CostsPane
from .database import DatabasePane
from .editor import EditorPane
from .planner import PlannerPane
from .schedules import SchedulesPane
from .settings import SettingsPane

__all__ = [
    "CostsPane",
    "DatabasePane",
    "EditorPane",
    "PlannerPane",
    "SchedulesPane",
    "SettingsPane",
]
