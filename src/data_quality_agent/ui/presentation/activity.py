"""Live run monitor and recent activity panels."""

from __future__ import annotations

import html
import json
from typing import TYPE_CHECKING

import streamlit as st

from data_quality_agent.persistence.models import AgentStep, IncidentAction, IncidentWorkflow
from data_quality_agent.ui.constants import IDLE_REFRESH_SECONDS, LIVE_REFRESH_SECONDS
from data_quality_agent.ui.presentation.graph import render_pipeline_graph
from data_quality_agent.ui.presentation.runs import continuation_trackers
from data_quality_agent.ui.view_model import RunGroup, RunTracker, format_log_line, group_runs

if TYPE_CHECKING:
    from data_quality_agent.service import PipelineService


def _monitor_state(
    service: PipelineService, group: RunGroup, incident: IncidentWorkflow | None, actions: list[IncidentAction],
) -> tuple[str, str, bool]:
    running_action = any(service.is_action_in_flight(action.action_id) for action in actions)
    if incident is not None:
        states = {
            "investigating": ("Agents investigating", "The team is analyzing the current attempt."),
            "correcting": ("Correction in progress", "The new attempt is being processed."),
            "waiting_for_action": (
                "Waiting for automatic action",
                "The agent session is waiting while the action is processed."
                if running_action else
                "Cannot confirm the worker in this process. If it has stopped, resume it from Remediation.",
            ),
            "awaiting_correction": (
                "Manual correction required", "Investigation is complete; correct the batch to start a new attempt.",
            ),
            "unresolved": ("Unresolved", "Review the diagnosis and next steps in Remediation."),
            "analysis_failed": ("Analysis interrupted", "Review the errors and resume options."),
            "resolved": ("Incident resolved", "The result was confirmed by deterministic verification."),
        }
        title, detail = states[incident.status]
        live = running_action or group.latest.status == "running" or incident.status in {"investigating", "correcting"}
        return title, detail, live
    if group.latest.status == "running":
        return "Run in progress", "The run may be in progress or may have been interrupted.", True
    if group.latest.status == "succeeded":
        return "Run completed", "The approved batch was loaded and verified.", False
    return (
        "Run blocked" if group.latest.status == "blocked" else "Run failed",
        "Review the details and logs to identify the problem.", False,
    )


def _step_summary(step: AgentStep) -> str:
    if step.kind == "completed":
        try:
            data = json.loads(step.message)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(data, dict) and isinstance(data.get("summary"), str):
                return data["summary"]
    return step.message


def render_activity_monitor(service: PipelineService, group: RunGroup) -> None:
    incident = service.incidents.get_for_run(group.primary.run_id)
    actions = service.actions.list_actions(incident.incident_id) if incident else []
    _, _, initial_live = _monitor_state(service, group, incident, actions)
    primary_id = group.primary.run_id
    initial_state = (group.latest.status, incident.status if incident is not None else None)
    refresh_interval = LIVE_REFRESH_SECONDS if initial_live else IDLE_REFRESH_SECONDS

    @st.fragment(run_every=refresh_interval)
    def monitor() -> None:
        groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
        current = next((item for item in groups if item.primary.run_id == primary_id), None)
        if current is None:
            st.warning("This run is no longer available. Refresh the page.")
            return
        workflow = service.incidents.get_for_run(primary_id)
        current_actions = service.actions.list_actions(workflow.incident_id) if workflow else []
        title, detail, live = _monitor_state(service, current, workflow, current_actions)
        current_state = (current.latest.status, workflow.status if workflow is not None else None)
        if current_state != initial_state or (initial_live and not live):
            st.rerun()

        st.markdown(
            '<div class="studio-monitor"><div class="studio-kicker">Run monitor</div>'
            f'<div class="studio-status">{html.escape(title)}</div>'
            f'<div class="studio-detail">{html.escape(detail)}</div></div>',
            unsafe_allow_html=True,
        )
        st.caption(f"Status is refreshed automatically every {refresh_interval} seconds.")
        st.markdown("**Run progress**")
        primary = RunTracker.from_events(service.runs.get_events(primary_id))
        render_pipeline_graph(
            primary, continuation_trackers(service, current),
            incident_status=workflow.status if workflow is not None else None,
        )

    monitor()


def render_recent_activity(service: PipelineService, group: RunGroup) -> None:
    incident = service.incidents.get_for_run(group.primary.run_id)
    actions = service.actions.list_actions(incident.incident_id) if incident else []
    _, _, live = _monitor_state(service, group, incident, actions)
    primary_id = group.primary.run_id

    @st.fragment(run_every=LIVE_REFRESH_SECONDS if live else IDLE_REFRESH_SECONDS)
    def recent_activity() -> None:
        groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
        current = next((item for item in groups if item.primary.run_id == primary_id), None)
        if current is None:
            st.warning("This run is no longer available.")
            return
        sessions = [
            session for run_id in current.run_ids for session in service.incidents.list_sessions(run_id)
        ]
        steps = sorted(
            (step for session in sessions for step in service.incidents.list_steps(session.session_id)),
            key=lambda step: step.timestamp, reverse=True,
        )
        with st.expander("Recent agent activity", expanded=bool(steps)):
            if not steps:
                st.caption("There is no agent activity for this run yet.")
            else:
                roles = {"orchestrator": "Orchestrator", "investigation": "Investigation",
                         "remediation": "Remediation", "verification": "Verification"}
                kinds = {"started": "started", "completed": "completed", "tool": "used a tool",
                         "action": "action", "blocked": "blocked", "error": "error"}
                for step in steps[:4]:
                    st.caption(
                        f"{step.timestamp.astimezone():%H:%M:%S} · "
                        f"{roles.get(step.agent, step.agent)} · {kinds.get(step.kind, step.kind)}"
                    )
                    st.text(_step_summary(step)[:300])
                st.caption("See the sections below for the full history.")

        events = service.runs.get_events(current.latest.run_id)
        logs = [event for event in events if event.kind.value == "log"]
        with st.expander("Recent logs for the current attempt"):
            if logs:
                st.code("\n".join(format_log_line(event) for event in logs[-5:]), language=None)
            else:
                st.caption("There are no logs for this attempt yet.")
            st.caption("See the sections below for filters, audit details, and exports.")

    recent_activity()
