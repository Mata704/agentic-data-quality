from pathlib import Path
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from streamlit.testing.v1 import AppTest

from data_quality_agent.persistence import Database, RunRepository
from data_quality_agent.evaluation.models import (
    EvaluationAgentDiagnostic,
    EvaluationCaseResult,
    EvaluationReport,
)
from data_quality_agent.evaluation.storage import EvaluationRepository
from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.persistence.models import ModelCall
from data_quality_agent.persistence.memory import MemoryRepository
from data_quality_agent.persistence.telemetry import TelemetryRepository
from data_quality_agent.simulator.engine import DATASETS_DIR, SCENARIOS_DIR, PipelineSimulator
from data_quality_agent.simulator.destination import SQLiteDestination
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.models import EventKind, PipelineEvent, StageName
from data_quality_agent.ui.evaluations import _build_evaluation_logs
from data_quality_agent.ui.view_model import RunTracker, StepState, group_runs, run_metrics

APP_PATH = Path(__file__).parents[1] / "src" / "data_quality_agent" / "ui" / "app.py"


def test_internal_screens_do_not_enable_streamlit_multipage_navigation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.runtime.pages_manager import PagesManager

    monkeypatch.setattr(PagesManager, "uses_pages_directory", None)
    PagesManager(str(APP_PATH))

    assert PagesManager.uses_pages_directory is False


@pytest.fixture
def ui_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path / "runs" / "pipelines.sqlite3"


@pytest.fixture
def simulator(tmp_path: Path) -> PipelineSimulator:
    return PipelineSimulator(warehouse_path=tmp_path / "output.sqlite3")


@pytest.fixture
def agent_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_agents import scripted_model

    def factory(name: str):
        return scripted_model()
    monkeypatch.setattr("data_quality_agent.harness.model.configured_model", factory)
    monkeypatch.setattr("data_quality_agent.ui.incidents.configured_model", factory)


def test_tracker_shows_the_current_step_while_the_run_is_in_progress(
    simulator: PipelineSimulator,
) -> None:
    tracker = RunTracker()
    snapshots: list[list[StepState]] = []

    def listener(event: PipelineEvent) -> None:
        tracker.apply(event)
        if event.kind == EventKind.STAGE_STARTED and event.stage == StageName.DATA_QUALITY:
            assert tracker.current_step is not None
            assert tracker.current_step.stage == StageName.DATA_QUALITY
            snapshots.append([step.state for step in tracker.steps])

    simulator.run(SCENARIOS_DIR / "quality_issues.json", on_event=listener)

    assert snapshots == [[
        StepState.SUCCEEDED, StepState.SUCCEEDED, StepState.RUNNING,
        StepState.QUEUED, StepState.QUEUED, StepState.QUEUED,
    ]]
    assert tracker.current_step is None
    assert [step.state for step in tracker.steps] == [
        StepState.SUCCEEDED, StepState.SUCCEEDED, StepState.FAILED,
        StepState.WAITING, StepState.SKIPPED, StepState.SKIPPED,
    ]


def test_metrics_summarize_a_blocked_run(simulator: PipelineSimulator) -> None:
    result = simulator.run(SCENARIOS_DIR / "quality_issues.json")

    metrics = run_metrics(result)

    assert metrics.records_received == 41
    assert metrics.records_loaded == 0
    assert metrics.rules_failed == 5
    assert metrics.rows_affected == 5


def test_restarting_agent_analysis_clears_the_previous_stage_end(simulator: PipelineSimulator) -> None:
    result = simulator.run(SCENARIOS_DIR / "quality_issues.json")
    tracker = RunTracker.from_events(result.events)
    tracker.apply(PipelineEvent(
        sequence=len(result.events), run_id=result.run_id, kind=EventKind.STAGE_STARTED,
        stage=StageName.AGENT_INTERVENTION, timestamp=result.events[-1].timestamp + timedelta(seconds=1),
        message="Resume agent investigation.",
    ))
    assert tracker.current_step.stage == StageName.AGENT_INTERVENTION
    assert tracker.current_step.duration_seconds is None


def test_app_runs_selected_scenarios_and_keeps_their_history(ui_database: Path, agent_model: None) -> None:
    database = ui_database
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    assert not app.exception

    app.selectbox(key="scenario").select("orders-quality-issues")
    app.button(key="execute_pipeline").click().run()
    assert app.selectbox(key="scenario").disabled is True
    assert app.session_state["show_new_run_dialog"] is True
    app.button(key="close_new_run_dialog").click().run()
    app.button(key="new_run").click().run()
    app.selectbox(key="scenario").select("healthy-orders")
    app.button(key="execute_pipeline").click().run()

    assert not app.exception
    assert app.subheader[0].value == "✅ Completed — healthy-orders"
    assert len(app.radio(key="selected_run").options) == 2
    assert [tab.label for tab in app.tabs] == [
        "Main run", "Remediation", "Observability",
    ]
    assert "Observability" not in app.radio(key="workspace_page").options
    assert any(
        widget.key.startswith("data_view_") for widget in app.tabs[0].selectbox
    )
    assert any(metric.label == "Input tokens" for metric in app.tabs[2].metric)

    blocked = RunRepository(Database(database)).list_runs(status="blocked")[0]
    app.radio(key="selected_run").set_value(blocked.run_id).run()

    assert app.subheader[0].value == "⛔ Blocked — orders-quality-issues"
    assert app.tabs[1].label == "⚠️ Remediation"
    assert any("Failed rules" in markdown.value for markdown in app.markdown)

    # The history lives in SQLite, so a new browser session sees the same runs.
    fresh = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    assert len(fresh.radio(key="selected_run").options) == 2
    assert fresh.subheader[0].value == "✅ Completed — healthy-orders"


def test_new_run_dialog_closes_and_stays_closed_until_requested(ui_database: Path) -> None:
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    assert any(widget.key == "scenario" for widget in app.selectbox)

    app.button(key="close_new_run_dialog").click().run()

    assert not app.exception
    assert app.session_state["show_new_run_dialog"] is False
    assert not any(widget.key == "scenario" for widget in app.selectbox)

    app.run()
    assert not any(widget.key == "scenario" for widget in app.selectbox)


def test_ui_navigation_and_new_run_controls_use_english_labels(ui_database: Path) -> None:
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    navigation = app.radio(key="workspace_page")
    assert navigation.label == "Workspace"
    assert navigation.options == ["Runs", "Evaluations", "Memory"]
    assert app.button(key="new_run").label == "＋ New run"
    assert app.button(key="close_new_run_dialog").label == "Close"
    assert app.radio(key="input_mode").options == ["Sample scenario", "Custom batch"]
    assert app.selectbox(key="execution_model").label == "OpenAI model"

    app.button(key="close_new_run_dialog").click().run()
    app.radio(key="workspace_page").set_value("Evaluations").run()
    assert any(header.value == "Evaluations" for header in app.header)
    app.radio(key="workspace_page").set_value("Memory").run()
    assert any(header.value == "Memory" for header in app.header)
    app.radio(key="workspace_page").set_value("Runs").run()
    assert any("There are no runs yet." in item.value for item in app.info)

    for old_page, new_page in (
        ("Execuções", "Runs"),
        ("Avaliação", "Evaluations"),
        ("Memória", "Memory"),
        ("Observabilidade", "Runs"),
    ):
        legacy = AppTest.from_file(str(APP_PATH), default_timeout=30)
        legacy.session_state["workspace_page"] = old_page
        if old_page == "Execuções":
            legacy.session_state["input_mode"] = "Lote próprio"
            legacy.session_state["execution_model"] = "Outro"
        legacy.run()
        assert legacy.radio(key="workspace_page").value == new_page
        if old_page == "Execuções":
            assert legacy.radio(key="input_mode").value == "Custom batch"
            assert legacy.selectbox(key="execution_model").value == "Other"


def test_completed_execution_dialog_waits_for_user_to_close(ui_database: Path) -> None:
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.button(key="execute_pipeline").click().run()
    service = PipelineService(ui_database)
    [run] = service.runs.list_runs()

    assert not app.exception
    assert app.session_state["show_new_run_dialog"] is True
    assert app.session_state["completed_dialog_run"] == run.run_id
    assert any(button.key == "close_new_run_dialog" for button in app.button)
    assert app.button(key="execute_pipeline").disabled is True
    assert app.selectbox(key="scenario").value == "healthy-orders"
    assert app.selectbox(key="scenario").disabled is True
    assert app.selectbox(key="execution_model").disabled is True
    assert any("studio-node" in item.value for item in app.markdown)
    assert any(expander.label.startswith("✅ Ingestion") for expander in app.expander)
    app.run()
    assert app.session_state["show_new_run_dialog"] is True
    assert len(service.runs.list_runs()) == 1

    app.button(key="close_new_run_dialog").click().run()
    assert app.session_state["show_new_run_dialog"] is False
    assert "completed_dialog_run" not in app.session_state
    assert app.radio(key="selected_run").value == run.run_id
    app.button(key="new_run").click().run()
    assert any(button.key == "execute_pipeline" for button in app.button)


def test_missing_agent_configuration_preserves_incident_and_reports_error(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_model(name: str) -> str:
        raise ValueError("OPENAI_API_KEY is not configured.")

    monkeypatch.setattr("data_quality_agent.harness.model.configured_model", missing_model)
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.button(key="execute_pipeline").click().run()
    assert not app.error
    app.button(key="new_run").click().run()
    app.selectbox(key="scenario").select("orders-quality-issues")
    app.button(key="execute_pipeline").click().run()

    service = PipelineService(ui_database)
    blocked = service.runs.list_runs(status="blocked")[0]
    assert service.incidents.get_for_run(blocked.run_id) is not None
    assert app.radio(key="selected_run").value == blocked.run_id
    assert any("OPENAI_API_KEY" in error.value for error in app.error)
    assert not any(widget.key == "run_agents" for widget in app.checkbox)
    assert any(button.key == f"analyze_{blocked.run_id}" for button in app.button)
    investigation = next(
        expander for expander in app.expander if expander.label == "Start or repeat investigation"
    )
    assert investigation.proto.expanded is False
    assert investigation.selectbox(key=f"incident_{blocked.run_id}_model").label == "OpenAI model"
    assert investigation.button(key=f"analyze_{blocked.run_id}").disabled is False
    remediation = next(tab for tab in app.tabs if tab.label == "⚠️ Remediation")
    assert remediation.button(key=f"analyze_{blocked.run_id}")


@pytest.mark.parametrize("scenario_file", ["quality_issues.json", "source_unavailable.json"])
def test_completed_dialog_points_to_required_actions(ui_database: Path, scenario_file: str) -> None:
    service = PipelineService(ui_database)
    run = service.run(SCENARIOS_DIR / scenario_file)
    summary = service.runs.get_summary(run.run_id)
    assert summary.status in {"blocked", "failed"}
    app = AppTest.from_file(str(APP_PATH), default_timeout=30)
    app.session_state["show_new_run_dialog"] = True
    app.session_state["completed_dialog_run"] = run.run_id
    app.run()

    assert not app.exception
    assert any(
        "on the **Runs** page" in error.value and "**⚠️ Remediation**" in error.value
        for error in app.error
    )
    assert any("studio-node" in item.value for item in app.markdown)
    assert app.session_state["show_new_run_dialog"] is True


def test_execution_uses_custom_model_for_automatic_investigation(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_agents import scripted_model

    selected = []

    def factory(name: str):
        selected.append(name)
        return scripted_model()

    monkeypatch.setattr("data_quality_agent.harness.model.configured_model", factory)
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.selectbox(key="execution_model").select("Other").run()
    app.text_input(key="execution_custom_model").set_value("my-custom-model")
    app.selectbox(key="scenario").select("orders-quality-issues")
    app.button(key="execute_pipeline").click().run()
    assert not app.exception
    assert selected == ["my-custom-model"]
    run = PipelineService(ui_database).runs.list_runs()[0]
    assert PipelineService(ui_database).incidents.list_sessions(run.run_id)


def test_frontend_accepts_corrections_for_the_same_incident(ui_database: Path, agent_model: None) -> None:
    database = ui_database
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.selectbox(key="scenario").select("orders-quality-issues")
    app.button(key="execute_pipeline").click().run()
    service = PipelineService(database)
    original = service.runs.list_runs()[0]
    assert service.incidents.list_sessions(original.run_id)
    records = json.loads((DATASETS_DIR / "orders.json").read_text(encoding="utf-8"))
    invalid = [dict(row) for row in records]
    invalid[0]["amount"] = -1

    app.text_area(key=f"corrected_batch_{original.run_id}").set_value(json.dumps(invalid))
    app.text_input(key=f"correction_reason_{original.run_id}").set_value("First correction.")
    agent_stage = next(
        stage for stage in service.runs.get_stages(original.run_id)
        if stage.name == StageName.AGENT_INTERVENTION
    )
    assert agent_stage.status.value == "succeeded"
    graph = next(markdown.value for markdown in app.markdown if "Agent intervention" in markdown.value)
    assert "color:#0f9f78" in graph
    correction = next(expander for expander in app.expander if expander.label == "Submit a manual correction")
    assert correction.proto.expanded is True
    next(button for button in app.button if button.label == "Validate and reprocess correction").click().run()
    latest = service.runs.list_runs()[0]
    assert latest.status == "blocked"
    assert service.incidents.get_for_run(latest.run_id).incident_id == original.run_id
    assert service.incidents.list_sessions(latest.run_id)

    app.text_area(key=f"corrected_batch_{latest.run_id}").set_value(json.dumps(records))
    app.text_input(key=f"correction_reason_{latest.run_id}").set_value("Corrected value.")
    next(button for button in app.button if button.label == "Validate and reprocess correction").click().run()
    assert not app.exception
    corrected = service.runs.list_runs()[0]
    assert corrected.status == "succeeded"
    assert service.incidents.get_for_run(corrected.run_id).status == "resolved"
    assert app.tabs[1].label == "Remediation"
    assert len(service.incidents.list_attempts(original.run_id)) == 3
    assert any("Incident resolved" in success.value for success in app.success)

    fresh = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    assert any(original.run_id in caption.value for caption in fresh.caption)
    assert any("Incident resolved" in success.value for success in fresh.success)


def test_rule_change_ui_requires_attestation_and_a_second_approver(ui_database: Path, agent_model: None) -> None:
    database = ui_database
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.selectbox(key="scenario").select("orders-late-low-volume")
    app.button(key="execute_pipeline").click().run()
    incident_id = PipelineService(database).runs.list_runs()[0].run_id

    app.text_input(key=f"rule_requester_{incident_id}").set_value("analyst")
    app.text_input(key=f"rule_reason_{incident_id}").set_value("Known partial delivery")
    app.number_input[0].set_value(25)
    request_button = next(button for button in app.form_submit_button if button.label.startswith("Request approval"))
    request_button.click().run()

    service = PipelineService(database)
    assert service.rule_changes.list_for_incident(incident_id) == []
    assert app.error

    app.checkbox(key=f"rule_request_attested_{incident_id}").check()
    next(button for button in app.form_submit_button if button.label.startswith("Request approval")).click().run()
    approval = service.rule_changes.list_for_incident(incident_id)[0]
    assert approval.status == "pending"

    app.text_input(key=f"rule_decider_{approval.approval_id}").set_value("reviewer")
    app.checkbox(key=f"rule_decider_attested_{approval.approval_id}").check()
    next(button for button in app.form_submit_button if button.label.startswith("Approve change")).click().run()

    assert not app.exception
    assert service.rule_changes.list_for_incident(incident_id)[0].status == "executed"
    assert any("30 → 25" in warning.value for warning in app.warning)
    assert any(
        "does not re-evaluate the batch" in warning.value
        for warning in app.warning
    )
    active_rule = next(
        rule for rule in service.current_pipeline("orders_daily").rules if rule.rule_id == "minimum-volume"
    )
    assert active_rule.minimum_count == 25


def test_ui_accepts_a_custom_batch_and_rejects_invalid_json(ui_database: Path) -> None:
    database = ui_database
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.radio(key="input_mode").set_value("Custom batch").run()
    app.text_area(key="new_batch_json").set_value("{bad")
    app.button(key="execute_pipeline").click().run()
    assert app.error
    assert PipelineService(database).runs.list_runs() == []

    payload = (DATASETS_DIR / "orders.json").read_text(encoding="utf-8")
    app.text_area(key="new_batch_json").set_value(payload)
    app.button(key="execute_pipeline").click().run()

    assert not app.exception
    [summary] = PipelineService(database).runs.list_runs()
    assert (summary.scenario_id, summary.status) == ("user-orders", "succeeded")
    assert len(PipelineService(database).runs.get_output(summary.run_id)) == 40


def test_ui_runs_evaluations_and_loads_persisted_history(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("data_quality_agent.ui.evaluations.configured_model", lambda name: f"openai:{name}")
    database = ui_database
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.radio(key="workspace_page").set_value("Evaluations").run()
    assert app.multiselect(key="evaluation_models").options == [
        "gpt-6-luna", "gpt-4.1-mini", "gpt-6.2-sol",
    ]
    app.multiselect(key="evaluation_cases").set_value(["healthy-orders"])
    app.multiselect(key="evaluation_models").set_value(["gpt-6-luna", "gpt-4.1-mini"])
    app.text_input(key="evaluation_custom_models").set_value("my-custom-model")
    app.button(key="execute_evaluation").click().run()

    assert not app.exception
    assert app.status[0].label == "Evaluation complete."
    assert app.status[0].state == "complete"
    [evaluation] = EvaluationRepository(Database(database)).list_reports()
    assert [item.model_name for item in evaluation[1].reports] == [
        "openai:gpt-6-luna", "openai:gpt-4.1-mini", "openai:my-custom-model",
    ]
    assert all(item.passed_cases == 1 for item in evaluation[1].reports)
    assert not any(widget.key == "evaluation_agents" for widget in app.checkbox)
    assert RunRepository(Database(database)).list_runs() == []
    assert any("Timeline" in markdown.value for markdown in app.markdown)
    assert any(
        button.label == "Download full evaluation logs"
        for button in app.get("download_button")
    )

    previous_id = evaluation[0]
    app.button(key="execute_evaluation").click().run()
    reports = EvaluationRepository(Database(database)).list_reports()
    assert len(reports) == 2
    assert app.selectbox(key="selected_evaluation").value == reports[0][0]
    assert reports[0][0] != previous_id
    assert previous_id in {evaluation_id for evaluation_id, _ in reports}

    fresh = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    fresh.radio(key="workspace_page").set_value("Evaluations").run()
    assert not fresh.exception
    assert fresh.selectbox(key="selected_evaluation").value == reports[0][0]


def test_evaluation_logs_export_includes_persisted_case_diagnostics(tmp_path: Path) -> None:
    database_path = tmp_path / "case" / "control.sqlite3"
    service = PipelineService(database_path)
    run = service.run(SCENARIOS_DIR / "duplicate_and_invalid_records.json")
    service.incidents.start_session("test-session", run.run_id)
    service.quarantine_failed_records(run.run_id, requested_by="remediation")
    AuditRepository(service.database).record(
        agent="investigation",
        tool="get_run_summary",
        source="local",
        arguments={"run_id": run.run_id},
        run_id=run.run_id,
        outcome="ok",
        detail="Run summary returned.",
        duration_ms=2,
    )
    TelemetryRepository(service.database).record(ModelCall(
        session_id=None,
        run_id=run.run_id,
        agent="investigation",
        model_name="openai:test-model",
        provider="openai",
        started_at=run.events[0].timestamp,
        duration_ms=120,
        outcome="error",
        input_tokens=25,
        output_tokens=3,
    ))
    now = datetime.now(timezone.utc)
    report = EvaluationReport(
        mode="agents",
        model_name="openai:test-model",
        started_at=now,
        finished_at=now,
        passed_cases=0,
        failed_cases=1,
        results=[
            EvaluationCaseResult(
                scenario_id="orders-duplicate-and-invalid",
                passed=False,
                run_id=run.run_id,
                checks=[],
                control_database=str(database_path),
            ),
        ],
    )

    exported = json.loads(_build_evaluation_logs(report, "evaluation-test"))

    assert exported["evaluation"]["id"] == "evaluation-test"
    assert exported["reports"][0]["failed_cases"] == 1
    [case] = exported["cases"]
    assert case["pipeline_events"]
    assert case["evaluation_case"]["agent"]["output_count"] == 39
    assert case["scenario"]["faults"][0]["kind"] == "duplicate_row"
    assert case["scenario_context_source"] == "current_bundle_fallback"
    assert case["run_details"][0]["summary"]["status"] == "blocked"
    assert case["run_details"][0]["stages"]
    assert {finding["rule_id"] for finding in case["run_details"][0]["findings"]} == {
        "unique-order", "valid-amount",
    }
    assert case["run_details"][0]["pipeline_definition"]["remediation"]["max_quarantine_fraction"] == 0.05
    assert case["incident_workflow"]["latest_run_id"] in case["run_ids"]
    assert case["tool_calls"][0]["tool"] == "get_run_summary"
    assert case["model_calls"][0]["outcome"] == "error"
    assert [item["position"] for item in case["quarantined_records"]] == [12, 40]
    assert case["quarantined_records"][1]["exact_duplicate_of_positions"] == [1]
    assert all("record" not in item for item in case["quarantined_records"])
    assert case["local_logs_available"] is True
    assert "control_database" not in case["result"]
    assert "raw model prompts or responses" in exported["notice"]


def test_ui_displays_model_validation_retry_diagnostics(ui_database: Path) -> None:
    now = datetime.now(timezone.utc)
    report = EvaluationReport(
        mode="agents",
        split="held_out",
        model_name="openai:test-model",
        started_at=now,
        finished_at=now,
        passed_cases=0,
        failed_cases=1,
        results=[
            EvaluationCaseResult(
                scenario_id="orders-schema-drift",
                passed=False,
                run_id="run-test",
                checks=[],
                agent_diagnostics=[
                    EvaluationAgentDiagnostic(
                        attempt_run_id="run-test",
                        timestamp=now,
                        agent="investigation",
                        kind="validation_retry",
                        message="Select schema_contract_mismatch.",
                    ),
                ],
            ),
        ],
    )
    EvaluationRepository(Database(ui_database)).save(report)
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.radio(key="workspace_page").set_value("Evaluations").run()

    assert not app.exception
    expander = next(item for item in app.expander if item.label == "Agent diagnostics")
    assert "Select schema_contract_mismatch." in expander.dataframe[0].value["Reason"].tolist()


def test_ui_hides_execution_button_while_evaluation_is_active(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.radio(key="workspace_page").set_value("Evaluations").run()
    app.session_state["active_evaluation_job"] = object()
    monkeypatch.setattr("data_quality_agent.ui.evaluations._show_evaluation_progress", lambda job: None)

    app.run()

    assert not app.exception
    assert not any(button.key == "execute_evaluation" for button in app.button)
    assert any("running in the background" in item.value for item in app.info)


def test_ui_rejects_more_than_three_evaluation_models(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("data_quality_agent.ui.evaluations.configured_model", lambda name: f"openai:{name}")
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.radio(key="workspace_page").set_value("Evaluations").run()
    app.multiselect(key="evaluation_models").set_value(["gpt-6-luna", "gpt-4.1-mini", "gpt-6.2-sol"])
    app.text_input(key="evaluation_custom_models").set_value("extra-model")
    app.button(key="execute_evaluation").click().run()
    assert any("three distinct models" in error.value for error in app.error)
    assert EvaluationRepository(Database(ui_database)).list_reports() == []


def test_monitor_shows_background_action_agent_steps_and_final_result(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_agents import scripted_model

    service = PipelineService(ui_database)
    source = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    started, release = Event(), Event()
    original_run = service._run

    def wait_for_release(*args, run_id=None, **kwargs):
        if run_id is not None:
            started.set()
            if not release.wait(timeout=30):
                raise TimeoutError("Test did not release the action worker.")
        return original_run(*args, run_id=run_id, **kwargs)

    monkeypatch.setattr(service, "_run", wait_for_release)
    try:
        outcome = service.analyze(source.run_id, scripted_model(action="quarantine_failed_records"))
        assert outcome.status == "waiting_for_action"
        assert started.wait(timeout=5)
        app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
        assert not app.exception
        assert any("Waiting for automatic action" in item.value for item in app.markdown)
        assert any("Status is refreshed automatically every 3 seconds" in item.value for item in app.caption)
        assert any("Recent agent activity" == item.label for item in app.expander)
        observability = next(tab for tab in app.tabs if tab.label == "Observability")
        recent_labels = {"Recent agent activity", "Recent logs for the current attempt"}
        assert recent_labels.issubset({expander.label for expander in observability.expander})
        assert all(
            expander in observability.expander
            for expander in app.expander if expander.label in recent_labels
        )
        assert any("Remediation" in item.value for item in app.caption)
        assert any("quarantine_failed_records" in item.value for item in app.text)
        assert not any(widget.key == "evaluation_cases" for widget in app.multiselect)
    finally:
        release.set()
    service.wait_for_background_actions(source.run_id, timeout=30)
    app.run()
    assert not app.exception
    assert any("Incident resolved" in item.value for item in app.markdown)
    assert any('aria-label="Automatic attempt 1"' in item.value for item in app.markdown)
    assert not any("Automatic refresh" in item.value for item in app.caption)

    app.radio(key="workspace_page").set_value("Evaluations").run()
    assert app.multiselect(key="evaluation_cases")
    assert not any(widget.key == "scenario" for widget in app.selectbox)


def test_ui_displays_recorded_tokens_and_filterable_logs(ui_database: Path) -> None:
    database = ui_database
    service = PipelineService(database)
    result = service.run(SCENARIOS_DIR / "healthy.json")
    TelemetryRepository(service.database).record(ModelCall(
        session_id=None, run_id=result.run_id, agent="quality", model_name="offline-example",
        provider="test", started_at=result.events[0].timestamp, duration_ms=150,
        outcome="ok", input_tokens=37, output_tokens=11,
    ))
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Input tokens"] == "37"
    assert metrics["Output tokens"] == "11"
    unrelated = service.run(SCENARIOS_DIR / "healthy.json")
    TelemetryRepository(service.database).record(ModelCall(
        session_id=None, run_id=unrelated.run_id, agent="quality", model_name="unrelated-model",
        provider="test", started_at=unrelated.events[0].timestamp, duration_ms=1,
        outcome="ok", input_tokens=999, output_tokens=999,
    ))
    TelemetryRepository(service.database).record(ModelCall(
        session_id=None, run_id=result.run_id, agent="quality", model_name="offline-example",
        provider="test", started_at=result.events[0].timestamp, duration_ms=200,
        outcome="error", input_tokens=None, output_tokens=None,
    ))
    app.run()
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Input tokens"] == "≥ 37"
    assert metrics["Output tokens"] == "≥ 11"
    assert metrics["Failed requests"] == "1"
    app.text_input(key=f"log_query_{result.run_id}").set_value("no-matching-event").run()
    assert any("0 of" in caption.value for caption in app.caption)
    observability = next(tab for tab in app.tabs if tab.label == "Observability")
    assert observability.metric[0].value == "≥ 37"
    assert not any(
        "unrelated-model" in str(table.value) for table in observability.dataframe
    )


def test_rule_change_ui_switches_threshold_before_submission(ui_database: Path) -> None:
    database = ui_database
    service = PipelineService(database)
    original = service.run(SCENARIOS_DIR / "late_and_low_volume.json")
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.selectbox(key=f"rule_choice_{original.run_id}").select("freshness").run()
    app.number_input[0].set_value(0)
    app.text_input(key=f"rule_requester_{original.run_id}").set_value("analyst")
    app.text_input(key=f"rule_reason_{original.run_id}").set_value("Require a fresh export")
    app.checkbox(key=f"rule_request_attested_{original.run_id}").check()
    next(button for button in app.form_submit_button if button.label.startswith("Request approval")).click().run()

    assert not app.exception
    [request] = service.rule_changes.list_for_incident(original.run_id)
    assert (request.attribute, request.proposed_value) == ("maximum_delay_minutes", 0)


def test_memory_can_be_invalidated_in_the_ui_and_remains_in_history(ui_database: Path) -> None:
    service = PipelineService(ui_database)
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    repository = MemoryRepository(service.database)
    audit = AuditRepository(service.database)

    def remember(run_id: str, content: str):
        evidence = audit.record(
            agent="investigation", tool="get_run_summary", source="local", arguments={},
            run_id=run_id, outcome="ok", detail="", duration_ms=1,
        )
        return repository.add(
            run_id=run_id, content=content, source_ref=f"tool:{evidence}",
            created_by="investigation", valid_days=30,
        )

    note = remember(run.run_id, "The source is unavailable.")
    other_run = service.run(SCENARIOS_DIR / "source_unavailable.json")
    other_note = remember(other_run.run_id, "The source timeout is intermittent.")
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    assert not any(tab.label == "Memory" for tab in app.tabs)
    app.radio(key="workspace_page").set_value("Memory").run()
    frame = next(table.value for table in app.dataframe if "Pipeline" in table.value.columns)
    assert set(frame["ID"]) == {note.memory_id, other_note.memory_id}
    app.text_input(key=f"memory_author_{note.memory_id}").set_value("Ana")
    app.button(key=f"submit_memory_{note.memory_id}").click().run()
    assert any("reason" in error.value for error in app.error)
    assert repository.get(note.memory_id).invalidated_at is None

    app.text_area(key=f"memory_reason_{note.memory_id}").set_value("The source was available.")
    app.button(key=f"submit_memory_{note.memory_id}").click().run()
    assert not app.exception
    assert repository.get(note.memory_id).invalidated_by == "Ana"
    assert repository.active_for_pipeline(run.pipeline_id) == [other_note]
    app.selectbox(key="memory_scope").select("All (including expired and invalidated)").run()
    assert not app.exception
    invalidated = next(
        memory for memory in repository.list_for_pipeline(run.pipeline_id)
        if memory.memory_id == note.memory_id
    )
    assert invalidated.invalidation_reason == "The source was available."
    frame = next(table.value for table in app.dataframe if "Invalidation evidence" in table.value.columns)
    row = frame.loc[frame["ID"] == note.memory_id].iloc[0]
    assert row["Status"] == "Invalidated"
    assert row["Reason"] == "The source was available."
    assert not any(button.key == f"submit_memory_{note.memory_id}" for button in app.button)


def test_ui_keeps_quarantine_disposition_subject_to_second_person_approval(ui_database: Path) -> None:
    database = ui_database
    service = PipelineService(database)
    original = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    service.incidents.start_session("setup", original.run_id)
    action = service.quarantine_failed_records(original.run_id, requested_by="remediation")
    service.incidents.finish_session("setup", error="Stopped after the action for human review.")
    service.incidents.set_status(original.run_id, "awaiting_correction", run_id=action["new_run_id"])
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    prefix = f"{original.run_id}_{original.run_id}_7"
    app.text_input(key=f"requester_{prefix}").set_value("analyst")
    app.text_input(key=f"request_reason_{prefix}").set_value("Review held row")
    app.checkbox(key=f"request_attested_{prefix}").check()
    next(button for button in app.form_submit_button if button.label == "Request approval").click().run()
    [request] = service.approvals.list_for_incident(original.run_id)
    app.text_input(key=f"decider_{request.approval_id}").set_value("analyst")
    app.checkbox(key=f"decider_attested_{request.approval_id}").check()
    next(button for button in app.form_submit_button if button.label == "Approve and execute").click().run()
    assert service.approvals.list_for_incident(original.run_id)[0].status == "pending"

    app.text_input(key=f"decider_{request.approval_id}").set_value("reviewer")
    next(button for button in app.form_submit_button if button.label == "Approve and execute").click().run()
    assert not app.exception
    assert service.approvals.list_for_incident(original.run_id)[0].status == "executed"
    assert service.actions.list_failed_records(original.run_id)[0].status == "released"
    assert len(service.runs.get_output(action["new_run_id"])) == 38


def test_ui_does_not_hide_unfinished_runs_and_their_logs(ui_database: Path) -> None:
    database = ui_database
    service = PipelineService(database)
    run = service.run(SCENARIOS_DIR / "healthy.json")
    with service.database.transaction() as connection:
        connection.execute("UPDATE pipeline_runs SET status = 'running', finished_at = NULL")
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not app.exception
    assert app.radio(key="selected_run").value == run.run_id
    assert any("has no final result yet" in warning.value for warning in app.warning)
    assert any("Timeline" in markdown.value for markdown in app.markdown)


def test_ui_clean_requires_confirmation_and_resets_the_screen(ui_database: Path, tmp_path: Path) -> None:
    database = ui_database
    service = PipelineService(database)
    service.run(SCENARIOS_DIR / "healthy.json")
    other_service = PipelineService(tmp_path / "other" / "control.sqlite3")
    other_run = other_service.run(SCENARIOS_DIR / "healthy.json")
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.session_state["database"] = str(other_service.database.path)
    app.run()
    assert len(app.radio(key="selected_run").options) == 1
    assert app.radio(key="selected_run").value != other_run.run_id
    assert not any(widget.key == "database" for widget in app.text_input)
    app.button(key="new_run").click().run()
    app.button(key="execute_pipeline").click().run()
    assert len(service.runs.list_runs()) == 2
    assert [run.run_id for run in other_service.runs.list_runs()] == [other_run.run_id]
    assert not any(widget.key == "history_search" for widget in app.text_input)
    assert not any(widget.key in {"history_status", "history_limit"} for widget in app.selectbox)
    assert not app.slider
    assert not any(expander.label == "Configuration" for expander in app.expander)
    app.button(key="clean_workspace").click().run()
    assert len(service.runs.list_runs()) == 2
    app.button(key="cancel_clean_workspace").click().run()
    assert len(service.runs.list_runs()) == 2
    assert not any(button.key == "confirm_clean_workspace" for button in app.button)
    app.session_state["stale_context"] = "Discard this state."
    app.radio(key="workspace_page").set_value("Memory").run()
    app.button(key="clean_workspace").click().run()
    app.button(key="confirm_clean_workspace").click().run()

    assert not app.exception
    assert not app.error
    assert service.runs.list_runs() == []
    assert app.radio(key="workspace_page").value == "Memory"
    assert not any(widget.key == "run_agents" for widget in app.checkbox)
    assert "database" not in app.session_state
    assert "stale_context" not in app.session_state
    assert "selected_run" not in app.session_state
    assert all(metric.value in {"N/A", "0"} for metric in app.metric)
    assert not any(button.key == "confirm_clean_workspace" for button in app.button)
    assert [run.run_id for run in other_service.runs.list_runs()] == [other_run.run_id]
    assert other_service.runs.get_output(other_run.run_id)
    app.radio(key="workspace_page").set_value("Runs").run()
    assert not any(widget.key == "scenario" for widget in app.selectbox)
    app.button(key="new_run").click().run()
    assert app.selectbox(key="scenario").value == "healthy-orders"
    app.button(key="execute_pipeline").click().run()
    assert not app.exception
    assert len(service.runs.list_runs()) == 1
    assert app.subheader[0].value == "✅ Completed — healthy-orders"


def test_ui_reports_clean_failure_without_clearing_session_state(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = ui_database
    service = PipelineService(database)
    service.run(SCENARIOS_DIR / "healthy.json")
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.session_state["stale_context"] = "Retain state on failure."

    def fail_clear(destination: SQLiteDestination) -> None:
        raise sqlite3.OperationalError("Warehouse locked for testing.")

    monkeypatch.setattr(SQLiteDestination, "clear", fail_clear)
    app.button(key="clean_workspace").click().run()
    app.button(key="confirm_clean_workspace").click().run()

    assert not app.exception
    assert any("Warehouse locked for testing." in error.value for error in app.error)
    assert len(service.runs.list_runs()) == 1
    assert app.session_state["stale_context"] == "Retain state on failure."
    assert app.session_state["confirm_clean"] is True


def test_clean_shows_loading_while_deleting_data(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import streamlit as st

    button = st.button
    clean = PipelineService.clean
    rendered = {}
    observed = []

    def track_button(label, **kwargs):
        rendered[kwargs.get("key")] = kwargs
        return button(label, **kwargs)

    def check_loading(service: PipelineService) -> None:
        observed.append(st.session_state["cleanup_in_progress"])
        assert rendered["confirm_clean_workspace"]["disabled"] is True
        assert rendered["confirm_clean_workspace"]["icon"] == ":material/progress_activity:"
        assert rendered["cancel_clean_workspace"]["disabled"] is True
        clean(service)

    monkeypatch.setattr(st, "button", track_button)
    monkeypatch.setattr(PipelineService, "clean", check_loading)
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.button(key="close_new_run_dialog").click().run()
    app.button(key="clean_workspace").click().run()
    app.button(key="confirm_clean_workspace").click().run()

    assert not app.exception
    assert observed == [True]
    assert "cleanup_in_progress" not in app.session_state
    assert not any(button.key == "confirm_clean_workspace" for button in app.button)


def test_clean_preserves_the_evaluation_page(ui_database: Path) -> None:
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.radio(key="workspace_page").set_value("Evaluations").run()

    app.button(key="clean_workspace").click().run()
    app.button(key="confirm_clean_workspace").click().run()

    assert not app.exception
    assert app.radio(key="workspace_page").value == "Evaluations"
    assert any(header.value == "Evaluations" for header in app.header)
    assert any("There are no saved evaluations yet." in item.value for item in app.info)
    app.radio(key="workspace_page").set_value("Runs").run()
    assert not any(widget.key == "scenario" for widget in app.selectbox)
    app.button(key="new_run").click().run()
    assert any(widget.key == "scenario" for widget in app.selectbox)


def test_clean_does_not_open_new_run_dialog_automatically(ui_database: Path) -> None:
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.button(key="close_new_run_dialog").click().run()

    app.button(key="clean_workspace").click().run()
    app.button(key="confirm_clean_workspace").click().run()

    assert not app.exception
    assert app.radio(key="workspace_page").value == "Runs"
    assert not any(widget.key == "scenario" for widget in app.selectbox)
    assert any(button.key == "new_run" for button in app.button)


def test_agent_created_attempt_is_inline_and_has_separate_collapsible_telemetry(
    ui_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_agents import scripted_model

    monkeypatch.setattr(
        "data_quality_agent.harness.model.configured_model",
        lambda name: scripted_model(action="quarantine_failed_records"),
    )
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    app.selectbox(key="scenario").select("orders-few-invalid")
    app.button(key="execute_pipeline").click().run()
    assert not app.exception
    service = PipelineService(ui_database)
    [action] = service.actions.list_actions()
    primary = action.source_run_id
    service.wait_for_background_actions(primary, timeout=30)
    app.run()
    [action] = service.actions.list_actions()
    child = action.result_run_id
    assert child is not None
    assert child != primary
    assert len(service.runs.list_runs()) == 2
    assert len(app.radio(key="selected_run").options) == 1
    assert app.radio(key="selected_run").value == primary
    assert app.subheader[0].value == "✅ Completed after remediation — orders-few-invalid"
    assert app.tabs[1].label == "Remediation"
    assert any("Main run: ⛔ Blocked" in caption.value for caption in app.caption)
    assert any("latest result: ✅ Completed" in caption.value for caption in app.caption)
    graph = next(markdown.value for markdown in app.markdown if 'aria-label="Automatic attempt 1"' in markdown.value)
    assert graph.index("Agent intervention") < graph.index('aria-label="Automatic attempt 1"')
    assert graph.index('aria-label="Automatic attempt 1"') < graph.rindex("Ingestion")
    for label in (
        "Agents and tokens · Automatic attempt 1",
        "Logs and audit · Automatic attempt 1",
        "Data and metrics · Automatic attempt 1",
    ):
        expander = next(expander for expander in app.expander if expander.label == label)
        assert expander.proto.expanded is False
    remediation = next(tab for tab in app.tabs if tab.label == "Remediation")
    assert not any(
        button.key.startswith(("analyze_", "recover_", "resume_"))
        for button in remediation.button
    )
    assert any(
        expander.label == "Data and metrics · Automatic attempt 1"
        for expander in remediation.expander
    )
    app.session_state["next_selected_run"] = child
    app.run()
    assert app.radio(key="selected_run").value == primary
    legacy = AppTest.from_file(str(APP_PATH), default_timeout=30)
    legacy.session_state["selected_run"] = child
    legacy.run()
    assert legacy.radio(key="selected_run").value == primary
    summary = service.runs.get_summary(primary)
    assert summary is not None
    for run_id, tokens in ((primary, 101), (child, 17)):
        TelemetryRepository(service.database).record(ModelCall(
            session_id=None, run_id=run_id, agent="reviewer", model_name="measured-test",
            provider="test", started_at=summary.started_at, duration_ms=1, outcome="ok",
            input_tokens=tokens, output_tokens=3,
        ))
    AuditRepository(service.database).record(
        agent="reviewer", tool="get_delivery_status", source="local", arguments={"run_id": child},
        run_id=child, outcome="ok", detail="secondary-only-marker", duration_ms=1,
    )
    totals = {primary: 0, child: 0}
    for call in TelemetryRepository(service.database).list_calls():
        assert call.input_tokens is not None
        totals[call.run_id] += call.input_tokens
    app.run()
    agents_tab = next(tab for tab in app.tabs if tab.label == "Observability")
    assert agents_tab.metric[0].value == f"{totals[primary]:,}"
    child_agents = next(
        expander for expander in agents_tab.expander
        if expander.label == "Agents and tokens · Automatic attempt 1"
    )
    assert child_agents.metric[0].value == f"{totals[child]:,}"
    child_logs = next(
        expander for expander in app.expander
        if expander.label == "Logs and audit · Automatic attempt 1"
    )
    rows = child_logs.dataframe[0].value
    assert set(rows["Run"]) == {child}
    assert any("secondary-only-marker" in message for message in rows["Message"])
    app.text_input(key=f"log_query_{primary}").set_value("secondary-only-marker").run()
    logs_tab = next(tab for tab in app.tabs if tab.label == "Observability")
    assert any(caption.value.startswith("0 of") for caption in logs_tab.caption)
    assert "Observability" not in app.radio(key="workspace_page").options


@pytest.mark.parametrize("status", ["running", "failed"])
def test_unfinished_and_failed_automatic_attempts_stay_in_the_primary_history_item(
    ui_database: Path, status: str,
) -> None:
    service = PipelineService(ui_database)
    primary = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    service.incidents.start_session("setup", primary.run_id)
    action = service.quarantine_failed_records(primary.run_id, requested_by="remediation")
    service.incidents.finish_session("setup", error="Stopped for review.")
    child = action["new_run_id"]
    with service.database.transaction() as connection:
        connection.execute("UPDATE pipeline_runs SET status = ? WHERE run_id = ?", (status, child))
        connection.execute(
            "UPDATE incident_actions SET status = 'running', result_run_id = NULL WHERE result_run_id = ?",
            (child,),
        )
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not app.exception
    assert app.radio(key="selected_run").value == primary.run_id
    assert len(app.radio(key="selected_run").options) == 1
    assert app.subheader[0].value.startswith(
        "🟡 Automatic remediation in progress" if status == "running"
        else "❌ Failed after automatic remediation"
    )
    assert app.tabs[1].label == ("Remediation" if status == "running" else "⚠️ Remediation")
    child_data = next(
        expander for expander in app.expander
        if expander.label == "Data and metrics · Automatic attempt 1"
    )
    if status == "running":
        assert any("has no final result yet" in warning.value for warning in child_data.warning)
    assert any('aria-label="Automatic attempt 1"' in markdown.value for markdown in app.markdown)


def test_grouping_keeps_chained_automatic_attempts_but_not_manual_corrections(ui_database: Path) -> None:
    service = PipelineService(ui_database)
    primary = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    service.incidents.start_session("setup", primary.run_id)
    service.quarantine_failed_records(primary.run_id, requested_by="remediation")
    [action] = service.actions.list_actions()
    summaries = service.runs.list_runs(limit=None)
    child = next(summary for summary in summaries if summary.run_id == action.result_run_id)
    grandchild = child.model_copy(update={
        "run_id": "grandchild", "status": "running", "started_at": child.started_at + timedelta(seconds=1),
    })
    manual = child.model_copy(update={"run_id": "manual-correction"})
    second_action = action.model_copy(update={
        "source_run_id": child.run_id, "result_run_id": None, "execution_run_id": grandchild.run_id,
    })

    groups = group_runs([grandchild, manual, *summaries], [second_action, action])

    assert len(groups) == 2
    automatic = next(group for group in groups if group.primary.run_id == primary.run_id)
    assert automatic.run_ids == [primary.run_id, child.run_id, grandchild.run_id]
    assert automatic.status == "running"
    assert next(group for group in groups if group.primary.run_id == manual.run_id).secondary == []
