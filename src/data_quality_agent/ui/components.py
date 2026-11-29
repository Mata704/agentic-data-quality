"""Compatibility exports for the pipeline presentation components.

New UI code should import from the focused modules under ``presentation``.
"""

from data_quality_agent.ui.constants import NEXT_SELECTION_KEY, SELECTED_RUN_KEY
from data_quality_agent.ui.forms import select_model
from data_quality_agent.ui.presentation.activity import render_activity_monitor, render_recent_activity
from data_quality_agent.ui.presentation.graph import render_pipeline_graph
from data_quality_agent.ui.presentation.runs import (
    continuation_trackers,
    render_data,
    render_history,
    render_live,
    render_result_details,
    render_run,
    render_steps,
)
from data_quality_agent.ui.presentation.styles import apply_theme

SELECTED_KEY = SELECTED_RUN_KEY

__all__ = [
    "NEXT_SELECTION_KEY",
    "SELECTED_KEY",
    "SELECTED_RUN_KEY",
    "apply_theme",
    "continuation_trackers",
    "render_activity_monitor",
    "render_data",
    "render_history",
    "render_live",
    "render_pipeline_graph",
    "render_recent_activity",
    "render_result_details",
    "render_run",
    "render_steps",
    "select_model",
]
