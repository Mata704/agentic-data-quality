"""Pipeline-stage graph rendering."""

import html

import streamlit as st

from data_quality_agent.simulator.models import StageName
from data_quality_agent.ui.view_model import (
    STEP_STATE_LABELS,
    RunTracker,
    StepState,
    StepView,
    format_duration,
)

_GRAPH_COLORS = {
    StepState.QUEUED: "#8794a7",
    StepState.RUNNING: "#d97706",
    StepState.SUCCEEDED: "#0f9f78",
    StepState.FAILED: "#dc4c64",
    StepState.SKIPPED: "#8794a7",
    StepState.WAITING: "#b7791f",
}


def _step_node(step: StepView) -> str:
    color = _GRAPH_COLORS[step.state]
    weight = "700" if step.state == StepState.RUNNING else "600"
    duration = format_duration(step.duration_seconds)
    details = STEP_STATE_LABELS[step.state] + (f" · {duration}" if duration else "")
    return (
        f'<div class="studio-node" style="border:1px solid {color}66;border-left:4px solid {color};'
        f'background:color-mix(in srgb, {color} 7%, transparent);border-radius:12px;'
        f'padding:10px 12px;font-size:0.85rem">'
        f'{step.icon} <span style="font-weight:{weight}">{html.escape(step.label)}</span><br>'
        f'<span style="color:{color};font-size:0.75rem">{html.escape(details)}</span></div>'
    )


def render_pipeline_graph(
    tracker: RunTracker, continuations: list[tuple[str, RunTracker]] | None = None,
    *, incident_status: str | None = None,
) -> None:
    arrow = '<div aria-hidden="true" style="color:#8794a7;align-self:center;font-weight:700">→</div>'
    stage_order = list(StageName)
    intervention = stage_order.index(StageName.AGENT_INTERVENTION)
    if incident_status in {"awaiting_correction", "unresolved", "resolved"}:
        step = next(step for step in tracker.steps if step.stage == StageName.AGENT_INTERVENTION)
        if step.state == StepState.WAITING:
            step.state = StepState.SUCCEEDED

    def chain(current: RunTracker, index: int) -> str:
        steps = current.steps
        if index:
            steps = [
                step for step in steps
                if not (step.stage == StageName.AGENT_INTERVENTION and step.started_at is None)
                and not (step.stage == StageName.REVALIDATION and step.state == StepState.SKIPPED)
            ]
        if not continuations or index >= len(continuations):
            return arrow.join(_step_node(step) for step in steps)
        before = [step for step in steps if stage_order.index(step.stage) <= intervention]
        after = [step for step in steps if step not in before and step.state != StepState.SKIPPED]
        label, child = continuations[index]
        nested = (
            f'<div role="group" aria-label="{html.escape(label)}" style="max-width:100%;'
            f'border:1px dashed #0d9488;border-radius:14px;padding:10px">'
            f'<div style="font-size:.75rem;color:#0d9488;font-weight:700;margin-bottom:8px">{html.escape(label)}</div>'
            f'<div style="display:flex;flex-wrap:wrap;gap:8px">{chain(child, index + 1)}</div></div>'
        )
        return arrow.join([
            *(_step_node(step) for step in before), nested, *(_step_node(step) for step in after),
        ])

    st.markdown(
        '<div style="display:flex;flex-wrap:wrap;gap:8px;margin:0.5rem 0 1rem 0">'
        + chain(tracker, 0) + "</div>",
        unsafe_allow_html=True,
    )
