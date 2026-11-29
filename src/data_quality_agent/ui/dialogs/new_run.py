"""New-run dialog and submission flow."""

from pathlib import Path

import streamlit as st

from data_quality_agent.corrections import MAX_BATCH_BYTES, parse_corrected_batch
import data_quality_agent.harness.model as model_config
from data_quality_agent.harness.team import AgentExecutionError
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR, load_scenario
from data_quality_agent.simulator.models import PipelineEvent, Scenario
from data_quality_agent.ui.constants import (
    COMPLETED_DIALOG_RUN_KEY,
    EXECUTION_ERROR_KEY,
    INPUT_MODE_KEY,
    INPUT_MODES,
    NEXT_SELECTION_KEY,
    NEW_RUN_DIALOG_KEY,
)
from data_quality_agent.ui.forms import select_model
from data_quality_agent.ui.presentation.runs import render_live
from data_quality_agent.ui.view_model import RunTracker

DEFAULT_SCENARIO = "healthy-orders"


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
        model_name = model_config.validate_model_name(model_name)
        records = parse_corrected_batch(payload) if payload is not None else None
        result = service.run(
            scenario, input_records=records, on_event=on_event,
        )
    except (OSError, ValueError) as error:
        st.error(f"The run did not finish: {error}")
        return
    st.session_state[COMPLETED_DIALOG_RUN_KEY] = result.run_id
    st.session_state[NEXT_SELECTION_KEY] = result.run_id
    if result.incident is not None:
        try:
            service.analyze(result.run_id, model_config.configured_model(model_name), on_event=on_event)
        except (AgentExecutionError, OSError, ValueError) as error:
            st.session_state[EXECUTION_ERROR_KEY] = f"Automatic investigation could not be completed: {error}"
    st.rerun()


def _new_run_form(service: PipelineService) -> None:
    completed_run_id = st.session_state.get(COMPLETED_DIALOG_RUN_KEY)
    completed = completed_run_id is not None
    model_name = select_model(key="execution", disabled=completed)
    mode = st.radio(
        "Data source", INPUT_MODES, horizontal=True, key=INPUT_MODE_KEY,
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
def new_run_dialog(service: PipelineService) -> None:
    _new_run_form(service)
    if st.button("Close", key="close_new_run_dialog"):
        st.session_state[NEW_RUN_DIALOG_KEY] = False
        st.session_state.pop(COMPLETED_DIALOG_RUN_KEY, None)
        st.rerun()
