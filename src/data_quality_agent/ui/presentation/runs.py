"""Pipeline run progress, history and result presentation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import streamlit as st

from data_quality_agent.persistence.models import RunSummary
from data_quality_agent.simulator.models import PipelineRun
from data_quality_agent.ui.constants import NEXT_SELECTION_KEY, SELECTED_RUN_KEY
from data_quality_agent.ui.presentation.graph import render_pipeline_graph
from data_quality_agent.ui.view_model import (
    RUN_BADGES,
    RunGroup,
    RunTracker,
    StepState,
    format_duration,
    format_log_line,
    group_runs,
    run_metrics,
)

if TYPE_CHECKING:
    from data_quality_agent.service import PipelineService

_HISTORY_BADGES = {status.value: label for status, label in RUN_BADGES.items()}
_HISTORY_BADGES["running"] = "🟡 Running"
_EXPANDED_STATES = {StepState.RUNNING, StepState.FAILED, StepState.WAITING}


def continuation_trackers(
    service: PipelineService, group: RunGroup,
) -> list[tuple[str, RunTracker]]:
    return [
        (f"Automatic attempt {index}", RunTracker.from_events(service.runs.get_events(summary.run_id)))
        for index, summary in enumerate(group.secondary, start=1)
    ]


def render_steps(tracker: RunTracker) -> None:
    for step in tracker.steps:
        duration = format_duration(step.duration_seconds)
        title = f"{step.icon} {step.label}" + (f" · {duration}" if duration else "")
        with st.expander(title, expanded=step.state in _EXPANDED_STATES):
            if step.logs:
                st.code("\n".join(format_log_line(event) for event in step.logs), language=None)
            else:
                st.caption("No records for this step.")


def render_live(
    placeholder: Any, tracker: RunTracker, scenario_id: str, *, service: PipelineService | None = None,
    show_graph: bool = True, completed: bool = False,
) -> None:
    primary = tracker
    continuations: list[tuple[str, RunTracker]] = []
    incident = None
    if service is not None and tracker.events:
        run_id = tracker.events[0].run_id
        incident = service.incidents.get_for_run(run_id)
        if incident is not None:
            groups = group_runs(
                service.incidents.list_attempts(incident.incident_id),
                service.actions.list_actions(incident.incident_id),
            )
            group = next(group for group in groups if run_id in group.run_ids)
            if group.primary.run_id != run_id:
                primary = RunTracker.from_events(service.runs.get_events(group.primary.run_id))
            continuations = continuation_trackers(service, group)
    with placeholder.container():
        if completed:
            st.markdown(f"### Run complete — {scenario_id}")
        else:
            st.subheader(f"🟡 Running — {scenario_id}")
        current = tracker.current_step
        if completed:
            st.caption("Progress and logs remain available until you close this dialog.")
        else:
            st.caption(f"Current step: **{current.label}**" if current else "Finishing the run…")
        if show_graph:
            render_pipeline_graph(
                primary, continuations,
                incident_status=incident.status if incident is not None else None,
            )
        render_steps(primary)
        for label, child in continuations:
            with st.expander(f"Logs · {label}"):
                render_steps(child)


def _local_time(summary: RunSummary) -> str:
    return summary.started_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def render_history(groups: list[RunGroup]) -> None:
    st.markdown("#### Runs")
    if not groups:
        st.info("There are no runs yet. Choose a scenario and click **Run pipeline**.")
        return
    statuses = [group.status for group in groups]
    st.caption("  ·  ".join(
        f"{label}: **{statuses.count(status)}**" for status, label in _HISTORY_BADGES.items()
    ))
    by_id = {group.primary.run_id: group for group in groups}
    roots = {run_id: group.primary.run_id for group in groups for run_id in group.run_ids}
    # A widget's value can only be changed before it is created in the rerun.
    if NEXT_SELECTION_KEY in st.session_state:
        requested = st.session_state.pop(NEXT_SELECTION_KEY)
        st.session_state[SELECTED_RUN_KEY] = roots.get(requested, requested)
    elif SELECTED_RUN_KEY in st.session_state:
        selected = st.session_state[SELECTED_RUN_KEY]
        st.session_state[SELECTED_RUN_KEY] = roots.get(selected, selected)
    if st.session_state.get(SELECTED_RUN_KEY) not in by_id:
        st.session_state.pop(SELECTED_RUN_KEY, None)
    st.radio(
        "Selected run",
        options=list(by_id),
        key=SELECTED_RUN_KEY,
        label_visibility="collapsed",
        format_func=lambda run_id: (
            f"{_HISTORY_BADGES[by_id[run_id].status]} · "
            f"{by_id[run_id].primary.scenario_id} · {_local_time(by_id[run_id].primary)}"
            + (
                f" · +{len(by_id[run_id].secondary)} automatic attempt"
                f"{'s' if len(by_id[run_id].secondary) != 1 else ''}"
                if by_id[run_id].secondary else ""
            )
        ),
    )


def render_run(
    result: PipelineRun, summary: RunSummary, *,
    continuations: list[tuple[str, RunTracker]] | None = None,
    current: RunSummary | None = None,
    incident_status: str | None = None,
    show_graph: bool = True,
) -> None:
    tracker = RunTracker.from_events(result.events)

    if continuations and current is not None and current.status == "running":
        status_label = "🟡 Automatic remediation in progress"
    elif continuations and current is not None and current.status == "succeeded":
        status_label = "✅ Completed after remediation"
    elif continuations and current is not None:
        status_label = f"{_HISTORY_BADGES[current.status]} after automatic remediation"
    else:
        status_label = _HISTORY_BADGES[current.status if current else summary.status]
    st.subheader(f"{status_label} — {result.scenario_id}")
    st.caption(
        f"Main run `{result.run_id}` · pipeline `{result.pipeline_id}` "
        f"(version `{summary.pipeline_version}`) · started {_local_time(summary)} · "
        f"initial quality `{result.quality_status.value}`"
    )
    if continuations:
        st.caption(
            f"Main run: {_HISTORY_BADGES[summary.status]} · "
            f"latest result: {_HISTORY_BADGES[current.status if current else summary.status]} · "
            f"{len(continuations)} automatic attempt{'s' if len(continuations) != 1 else ''}."
        )
        if current is not None:
            st.caption(f"Quality after remediation: `{current.quality_status.value}`.")
        if show_graph:
            render_pipeline_graph(tracker, continuations, incident_status=incident_status)
        with st.expander("Metrics and main run result"):
            render_result_details(result)
    else:
        render_result_details(result, graph=tracker if show_graph else None)


def render_result_details(result: PipelineRun, *, graph: RunTracker | None = None) -> None:
    metrics = run_metrics(result)
    cards = [*st.columns(3), *st.columns(3)]
    cards[0].metric("Records received", metrics.records_received)
    cards[1].metric("Records loaded", metrics.records_loaded)
    cards[2].metric("Duration", format_duration(metrics.duration_seconds) or "0 ms")
    cards[3].metric("Failed rules", metrics.rules_failed)
    cards[4].metric("Rows affected", metrics.rows_affected)
    cards[5].metric("Delay (min)", metrics.delay_minutes)

    if graph is not None:
        render_pipeline_graph(graph)
    if result.incident is not None:
        st.warning(f"Incident detected in this attempt: `{result.incident.kind}` — {result.incident.summary}")
    for error in result.errors:
        st.error(error)

    if result.findings:
        st.markdown("#### Failed rules")
        st.dataframe(
            [
                {
                    "Rule": finding.rule_id,
                    "Name": finding.rule_name,
                    "Severity": finding.severity.value,
                    "Affected rows": finding.affected_rows,
                    "Indexes": ", ".join(map(str, finding.row_indexes)),
                    "Message": finding.message,
                }
                for finding in result.findings
            ],
            hide_index=True,
            width="stretch",
        )


def render_data(result: PipelineRun) -> None:
    selected = st.selectbox(
        "Data view", ["Received", "Transformed", "Loaded"], key=f"data_view_{result.run_id}",
    )
    records = {
        "Received": result.input_records, "Transformed": result.records, "Loaded": result.output_records,
    }[selected]
    if records:
        st.dataframe(records, hide_index=True, width="stretch")
    else:
        st.info("There are no records in this view.")
    st.download_button(
        "Download run (JSON)", result.model_dump_json(indent=2),
        file_name=f"run-{result.run_id}.json", mime="application/json",
        key=f"download_run_{result.run_id}",
    )
