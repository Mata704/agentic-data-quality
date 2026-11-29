"""Data Quality Studio. Start with `uv run --locked data-quality-ui`."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import streamlit as st

from data_quality_agent.corrections import MAX_BATCH_BYTES, parse_corrected_batch
from data_quality_agent.harness.model import configured_model, validate_model_name
from data_quality_agent.harness.policies import PolicyDenied
from data_quality_agent.harness.team import AgentExecutionError
from data_quality_agent.persistence.memory import MemoryRepository
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR, load_scenario
from data_quality_agent.simulator.models import PipelineEvent, Scenario
from data_quality_agent.ui.components import (
    NEXT_SELECTION_KEY, SELECTED_KEY, apply_theme, continuation_trackers, render_data,
    render_activity_monitor, render_history, render_live, render_result_details, render_run, select_model,
    render_recent_activity,
)
from data_quality_agent.ui.evaluations import render_evaluations
from data_quality_agent.ui.incidents import render_incident
from data_quality_agent.ui.observability import (
    render_group_agents, render_group_logs,
)
from data_quality_agent.ui.view_model import RunTracker, group_runs

DEFAULT_SCENARIO = "healthy-orders"
_NEW_RUN_DIALOG_KEY = "show_new_run_dialog"
_NEW_RUN_DIALOG_SEEN_KEY = "new_run_dialog_seen"
_COMPLETED_DIALOG_RUN_KEY = "completed_dialog_run"


def load_scenarios() -> dict[str, tuple[Path, Scenario]]:
    scenarios = {}
    for path in sorted(SCENARIOS_DIR.glob("*.json")):
        scenario = load_scenario(path)
        scenarios[scenario.scenario_id] = (path, scenario)
    return dict(sorted(scenarios.items(), key=lambda item: item[0] != DEFAULT_SCENARIO))


def execute_run(
    scenario: Scenario, service: PipelineService, model_name: str, payload: str | None = None,
) -> None:
    placeholder = st.empty()
    tracker = RunTracker()

    def on_event(event: PipelineEvent) -> None:
        tracker.apply(event)
        render_live(placeholder, tracker, scenario.scenario_id, service=service)

    try:
        model_name = validate_model_name(model_name)
        records = parse_corrected_batch(payload) if payload is not None else None
        result = service.run(
            scenario, input_records=records, on_event=on_event,
        )
    except (OSError, ValueError) as error:
        st.error(f"The run did not finish: {error}")
        return
    st.session_state[_COMPLETED_DIALOG_RUN_KEY] = result.run_id
    st.session_state[NEXT_SELECTION_KEY] = result.run_id
    if result.incident is not None:
        try:
            service.analyze(result.run_id, configured_model(model_name), on_event=on_event)
        except (AgentExecutionError, OSError, ValueError) as error:
            st.session_state["execution_error"] = f"Automatic investigation could not be completed: {error}"
    st.rerun()


def _new_run_form(service: PipelineService) -> None:
    completed_run_id = st.session_state.get(_COMPLETED_DIALOG_RUN_KEY)
    completed = completed_run_id is not None
    model_name = select_model(key="execution", disabled=completed)
    mode = st.radio(
        "Data source", ["Sample scenario", "Custom batch"], horizontal=True, key="input_mode",
        disabled=completed,
    )
    payload = None
    uploaded = None
    if mode == "Sample scenario":
        scenarios = load_scenarios()
        scenario_id = st.selectbox("Scenario", options=list(scenarios), key="scenario", disabled=completed)
        _, scenario = scenarios[scenario_id]
        st.caption(scenario.description)
        if scenario.faults:
            st.caption("Simulated faults: " + ", ".join(fault.kind.value for fault in scenario.faults))
    else:
        scenario = Scenario(
            scenario_id="user-orders", pipeline_id="orders_daily", seed=0,
            description="User-submitted batch, without injected faults.", faults=[],
        )
        st.info(
            "Pipeline orders_daily · no injected faults · 1 MB limit. "
            "Synthetic data only; subsequent corrections remain linked to the same incident."
        )
    with st.form("start_pipeline"):
        if mode == "Custom batch":
            uploaded = st.file_uploader(
                "JSON batch", type=["json"], key="new_batch_upload", disabled=completed,
            )
            payload = st.text_area(
                "Or paste the JSON batch", value="[]", height=140, key="new_batch_json",
                help="A list of objects with order_id, customer_id, amount, and status. The uploaded file takes priority.",
                disabled=completed,
            )
        submitted = st.form_submit_button(
            "▶ Run pipeline", type="primary", key="execute_pipeline", disabled=completed,
        )
    if submitted:
        if uploaded is not None:
            if uploaded.size > MAX_BATCH_BYTES:
                st.error("The batch exceeds the 1 MB limit.")
                return
            try:
                payload = uploaded.getvalue().decode("utf-8-sig")
            except UnicodeError:
                st.error("The file must be encoded as UTF-8.")
                return
        execute_run(scenario, service, model_name, payload)
    if completed_run_id is not None:
        events = service.runs.get_events(completed_run_id)
        if not events:
            st.error("The run result is no longer available.")
        else:
            incident = service.incidents.get_for_run(completed_run_id)
            current = service.runs.get_summary(incident.latest_run_id if incident else completed_run_id)
            if (
                current is not None and current.status in {"blocked", "failed"}
                and (incident is None or incident.status != "resolved")
            ):
                state = "is blocked" if current.status == "blocked" else "has failed"
                st.error(
                    f"**The run {state}.** "
                    "Close this dialog and, on the **Runs** page, open this run's "
                    "**⚠️ Remediation** tab to review the actions you need to take "
                    "(investigation, correction, or approvals)."
                )
            render_live(
                st.empty(), RunTracker.from_events(events), scenario.scenario_id,
                service=service, completed=True,
            )


@st.dialog("New run", width="large", dismissible=False)
def _new_run_dialog(service: PipelineService) -> None:
    _new_run_form(service)
    if st.button("Close", key="close_new_run_dialog"):
        st.session_state[_NEW_RUN_DIALOG_KEY] = False
        st.session_state.pop(_COMPLETED_DIALOG_RUN_KEY, None)
        st.rerun()


def _memory(service: PipelineService) -> None:
    st.header("Memory")
    st.caption(
        "This area brings together memory from all pipelines. Notes are shared across runs "
        "of the same pipeline, saved automatically for 30 days, and used only as context. "
        "Anyone can invalidate a note with a reason; the supplied name is not authenticated."
    )
    scope = st.selectbox(
        "Notes", ["Active", "All (including expired and invalidated)"], key="memory_scope",
    )
    repository = MemoryRepository(service.database)
    memories = repository.list_all(active_only=scope == "Active")
    if not memories:
        st.info("There are no notes in this scope.")
    else:
        st.dataframe([
            {
                "Pipeline": memory.pipeline_id, "ID": memory.memory_id,
                "Note": memory.content, "Source": memory.source_ref,
                "Author": memory.created_by,
                "Created (UTC)": memory.created_at.isoformat(), "Valid until (UTC)": memory.valid_until.isoformat(),
                "Status": (
                    "Invalidated" if memory.invalidated_at else
                    "Expired" if memory.valid_until <= datetime.now(timezone.utc) else "Active"
                ),
                "Invalidated by": memory.invalidated_by or "",
                "Type": memory.invalidated_by_type or "",
                "Reason": memory.invalidation_reason or "",
                "Invalidation evidence": memory.invalidation_source_ref or "",
                "Invalidation run": memory.invalidation_run_id or "",
                "Invalidated (UTC)": memory.invalidated_at.isoformat() if memory.invalidated_at else "",
            } for memory in memories
        ], hide_index=True, width="stretch")
        for memory in memories:
            if memory.invalidated_at is not None:
                continue
            with st.expander(f"Invalidate note {memory.memory_id}"):
                with st.form(f"invalidate_memory_{memory.memory_id}"):
                    author = st.text_input("Name", max_chars=100, key=f"memory_author_{memory.memory_id}")
                    reason = st.text_area("Reason", max_chars=500, key=f"memory_reason_{memory.memory_id}")
                    if st.form_submit_button("Invalidate note", key=f"submit_memory_{memory.memory_id}"):
                        try:
                            repository.invalidate_by_user(
                                memory.memory_id, pipeline_id=memory.pipeline_id,
                                reason=reason, invalidated_by=author,
                            )
                        except (PolicyDenied, ValueError) as error:
                            st.error(str(error))
                        else:
                            st.rerun()


def _executions(service: PipelineService) -> None:
    groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
    if st.button("＋ New run", key="new_run", type="primary"):
        st.session_state.pop(_COMPLETED_DIALOG_RUN_KEY, None)
        st.session_state[_NEW_RUN_DIALOG_KEY] = True
    if not groups and not st.session_state.get(_NEW_RUN_DIALOG_SEEN_KEY):
        st.session_state[_NEW_RUN_DIALOG_SEEN_KEY] = True
        st.session_state[_NEW_RUN_DIALOG_KEY] = True
    if st.session_state.get(_NEW_RUN_DIALOG_KEY):
        _new_run_dialog(service)
    history, detail = st.columns([1.25, 3], gap="medium")
    with history:
        with st.container(border=True):
            render_history(groups)
    with detail:
        if not groups:
            st.info("Start a run to view its results.")
            return
        selected_id = st.session_state.get(SELECTED_KEY, groups[0].primary.run_id)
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


def _clean_workspace() -> None:
    page = st.session_state.get("workspace_page", "Runs")
    try:
        PipelineService().clean()
    except (OSError, ValueError, sqlite3.Error) as error:
        st.session_state["execution_error"] = (
            f"Cleanup could not be completed; some data may already have been deleted: {error}"
        )
        return
    st.session_state.clear()
    st.session_state["workspace_page"] = page
    st.session_state[_NEW_RUN_DIALOG_SEEN_KEY] = True


@st.dialog("Clean up data", width="small", dismissible=False)
def _confirm_clean_dialog() -> None:
    st.warning(
        "This cleanup cannot be undone. It deletes data, logs, memory, approvals, and reports "
        "from the control database, the warehouse, and all evaluations in the same folder. "
        "Proceed only when no runs are in progress."
    )
    st.caption("Scenarios, sample batches, and the MCP source are not changed.")
    cleaning = st.session_state.get("cleanup_in_progress", False)
    if cleaning:
        st.markdown(
            "<style>"
            ".st-key-confirm_clean_workspace [data-testid='stIconMaterial'] "
            "{animation:clean-spin 1s linear infinite;}"
            "@keyframes clean-spin {to {transform:rotate(360deg);}}"
            "</style>",
            unsafe_allow_html=True,
        )
    if error := st.session_state.pop("clean_dialog_error", None):
        st.error(error)
    cancel, confirm = st.columns(2)
    with cancel:
        if st.button("Cancel", key="cancel_clean_workspace", width="stretch", disabled=cleaning):
            st.session_state.pop("confirm_clean", None)
            st.rerun()
    with confirm:
        if st.button(
            "Confirm cleanup", key="confirm_clean_workspace", type="primary", width="stretch",
            disabled=cleaning, icon=":material/progress_activity:" if cleaning else None,
        ):
            st.session_state["cleanup_in_progress"] = True
            st.rerun()
    if cleaning:
        _clean_workspace()
        if "confirm_clean" in st.session_state:
            st.session_state.pop("cleanup_in_progress", None)
            st.session_state["clean_dialog_error"] = st.session_state.pop("execution_error")
        st.rerun()


def main() -> None:
    st.set_page_config(page_title="Data Quality Studio", page_icon="🧪", layout="wide")
    apply_theme()
    with st.sidebar:
        st.markdown('<div class="studio-label">Data Quality</div>', unsafe_allow_html=True)
        st.title("Studio")
        legacy_pages = {
            "Execuções": "Runs", "Avaliação": "Evaluations", "Memória": "Memory",
            "Observabilidade": "Runs",
        }
        saved_page = st.session_state.get("workspace_page")
        if saved_page in legacy_pages:
            st.session_state["workspace_page"] = legacy_pages[saved_page]
        legacy_modes = {"Cenário de exemplo": "Sample scenario", "Lote próprio": "Custom batch"}
        saved_mode = st.session_state.get("input_mode")
        if saved_mode in legacy_modes:
            st.session_state["input_mode"] = legacy_modes[saved_mode]
        page = st.radio(
            "Workspace", ["Runs", "Evaluations", "Memory"], key="workspace_page",
        )
        st.divider()
        st.caption("Incidents are investigated automatically by agents (OpenAI).")
        st.caption("Input/output tokens and models used. No monetary costs are shown.")
        if st.button("Clean up", key="clean_workspace", width="stretch"):
            st.session_state["confirm_clean"] = True
    if st.session_state.get("confirm_clean"):
        _confirm_clean_dialog()
    st.title("Data Quality Studio")
    st.caption("Follow every step from data processing through investigation to verified delivery.")
    if "execution_error" in st.session_state:
        st.error(st.session_state.pop("execution_error"))
    try:
        service = PipelineService()
    except (OSError, ValueError, sqlite3.Error) as error:
        st.error(f"Could not open the control database: {error}")
        return
    if page == "Evaluations":
        render_evaluations(service)
    elif page == "Memory":
        _memory(service)
    else:
        _executions(service)


main()
