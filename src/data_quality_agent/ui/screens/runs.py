"""Runs screen with history and the selected run's detail views."""

import streamlit as st

from data_quality_agent.service import PipelineService
from data_quality_agent.ui.constants import (
    COMPLETED_DIALOG_RUN_KEY,
    NEW_RUN_DIALOG_KEY,
    NEW_RUN_DIALOG_SEEN_KEY,
    SELECTED_RUN_KEY,
)
from data_quality_agent.ui.dialogs.new_run import new_run_dialog
from data_quality_agent.ui.incidents import render_incident
from data_quality_agent.ui.observability import render_group_agents, render_group_logs
from data_quality_agent.ui.presentation.activity import render_activity_monitor, render_recent_activity
from data_quality_agent.ui.presentation.runs import (
    continuation_trackers,
    render_data,
    render_history,
    render_live,
    render_result_details,
    render_run,
)
from data_quality_agent.ui.view_model import RunTracker, group_runs


def render_runs(service: PipelineService) -> None:
    groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
    if st.button("＋ New run", key="new_run", type="primary"):
        st.session_state.pop(COMPLETED_DIALOG_RUN_KEY, None)
        st.session_state[NEW_RUN_DIALOG_KEY] = True
    if not groups and not st.session_state.get(NEW_RUN_DIALOG_SEEN_KEY):
        st.session_state[NEW_RUN_DIALOG_SEEN_KEY] = True
        st.session_state[NEW_RUN_DIALOG_KEY] = True
    if st.session_state.get(NEW_RUN_DIALOG_KEY):
        new_run_dialog(service)
    history, detail = st.columns([1.25, 3], gap="medium")
    with history:
        with st.container(border=True):
            render_history(groups)
    with detail:
        if not groups:
            st.info("Start a run to view its results.")
            return
        selected_id = st.session_state.get(SELECTED_RUN_KEY, groups[0].primary.run_id)
        group = next(group for group in groups if group.primary.run_id == selected_id)
        summary = group.primary
        render_activity_monitor(service, group)
        result = service.runs.get_run(selected_id)
        incident = service.incidents.get_for_run(selected_id)
        remediation_label = (
            "⚠️ Remediation"
            if group.status in {"blocked", "failed"} and (incident is None or incident.status != "resolved")
            else "Remediation"
        )
        principal, remediation, observability = st.tabs([
            "Main run", remediation_label, "Observability",
        ])
        with principal:
            if summary.status == "running":
                st.warning(
                    "This run has no final result yet. It may still be running or may have been interrupted. "
                    "Its status and logs are checked automatically; the run will not be repeated."
                )
                render_live(
                    st.empty(), RunTracker.from_events(service.runs.get_events(selected_id)), summary.scenario_id,
                    service=service, show_graph=False,
                )
            elif result is None:
                st.error("The selected run is unavailable.")
            else:
                render_run(
                    result, summary, continuations=continuation_trackers(service, group), current=group.latest,
                    show_graph=False,
                )
                render_data(result)
                pipeline = service.runs.get_pipeline(result.pipeline_id, summary.pipeline_version)
                with st.expander("Rules for this run"):
                    if pipeline is not None:
                        st.json(pipeline.model_dump(mode="json"))
                    else:
                        st.error("The historical definition for this run could not be found.")
        with remediation:
            if result is None:
                st.info("Remediation is available after the main run has a result.")
            elif incident is None:
                st.success("No incident. Quality checks passed and delivery was verified.")
            else:
                render_incident(service, result)
            for index, secondary in enumerate(group.secondary, start=1):
                with st.expander(f"Data and metrics · Automatic attempt {index}"):
                    st.caption(f"Technical ID: `{secondary.run_id}` · status `{secondary.status}`")
                    child = service.runs.get_run(secondary.run_id)
                    if child is None:
                        st.warning("This attempt has no final result yet; check its logs.")
                    else:
                        render_result_details(child)
                        render_data(child)
        with observability:
            render_recent_activity(service, group)
            st.caption(
                "Agents, tokens, logs, and audit data for this run and its automatic attempts only. "
                "Usage and records are shown separately for each attempt."
            )
            render_group_agents(service, group, key=selected_id)
            render_group_logs(service, group, key=selected_id)
