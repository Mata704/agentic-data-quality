import json
from pathlib import Path

import pytest

from data_quality_agent.evaluation import evaluate_cases, load_cases
from data_quality_agent.evaluation.cli import main
from data_quality_agent.evaluation.runner import evaluate_comparison
from data_quality_agent.evaluation.storage import EvaluationRepository
from data_quality_agent.harness.model import configured_model, validate_model_name
from data_quality_agent.harness.team import AgentExecutionError
from data_quality_agent.persistence.database import Database
from data_quality_agent.service import PipelineService


def test_deterministic_evaluation_checks_all_versioned_scenarios(tmp_path: Path) -> None:
    report = evaluate_cases(workdir=tmp_path)

    assert report.mode == "deterministic"
    assert report.split == "all"
    assert report.schema_version == 4
    assert report.passed_cases == 8
    assert report.failed_cases == 0
    assert all(
        result.evaluation_case is not None and result.scenario is not None for result in report.results
    )
    assert {result.scenario_id for result in report.results} == {
        case.scenario_id for case in load_cases()
    }


def test_held_out_split_runs_only_reserved_regression_cases(tmp_path: Path) -> None:
    report = evaluate_cases(split="held_out", workdir=tmp_path)

    assert report.split == "held_out"
    assert {result.scenario_id for result in report.results} == {
        case.scenario_id for case in load_cases() if case.split == "held_out"
    }


def test_evaluation_rejects_unknown_scenarios_and_missing_agent_model() -> None:
    with pytest.raises(ValueError, match="Unknown evaluation scenario"):
        evaluate_cases(scenario_ids=["not-a-scenario"])
    with pytest.raises(ValueError, match="agent model is required"):
        evaluate_cases(with_agents=True)


def test_cli_emits_a_machine_readable_report(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("data_quality_agent.evaluation.cli.configured_model", lambda name: f"openai:{name}")
    exit_code = main(["--scenario", "healthy-orders"])

    assert exit_code == 0
    [report] = json.loads(capsys.readouterr().out)["reports"]
    assert report["mode"] == "agents"


def test_evaluation_report_history_and_case_logs_survive_a_new_session(tmp_path: Path) -> None:
    report = evaluate_cases(scenario_ids=["healthy-orders"], workdir=tmp_path / "cases")
    database = Database(tmp_path / "history.sqlite3")
    evaluation_id = EvaluationRepository(database).save(report)
    [stored] = EvaluationRepository(Database(database.path)).list_reports()

    assert stored[0] == evaluation_id
    assert stored[1] == report
    assert Path(stored[1].results[0].control_database).is_file()


def test_model_selection_ignores_environment_model_and_validates_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "ignored-model")
    assert configured_model() == "openai:gpt-6-luna"
    assert configured_model(" custom-model ") == "openai:custom-model"
    with pytest.raises(ValueError):
        validate_model_name("openai:gpt-4.1")
    with pytest.raises(ValueError):
        validate_model_name(" ")


def test_comparison_uses_same_cases_and_keeps_history(tmp_path: Path) -> None:
    comparison = evaluate_comparison(
        ["openai:gpt-4.1-mini", "openai:custom-model"],
        scenario_ids=["healthy-orders"], workdir=tmp_path / "cases",
    )
    assert comparison.error is None
    assert [report.model_name for report in comparison.reports] == ["openai:gpt-4.1-mini", "openai:custom-model"]
    assert all([result.scenario_id for result in report.results] == ["healthy-orders"]
               for report in comparison.reports)
    paths = [report.results[0].control_database for report in comparison.reports]
    assert len(set(paths)) == 2
    repository = EvaluationRepository(Database(tmp_path / "control.sqlite3"))
    evaluation_id = repository.save(comparison)
    assert repository.list_reports() == [(evaluation_id, comparison)]


def test_comparison_reports_model_and_scenario_progress() -> None:
    progress: list[str] = []

    comparison = evaluate_comparison(
        ["openai:test-model"], scenario_ids=["healthy-orders"], on_progress=progress.append,
    )

    assert comparison.error is None
    assert progress == [
        "Modelo 1/1: test-model",
        "test-model · Scenario 1/1: healthy-orders",
    ]


def test_comparison_keeps_agent_failures_as_failed_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    original = evaluate_cases
    called = []

    def run_case(**kwargs):
        called.append(kwargs["model"])
        report = original(**kwargs)
        if len(called) == 1:
            result = report.results[0].model_copy(update={
                "error_type": "AgentExecutionError",
                "error_message": "UnexpectedModelBehavior: Exceeded maximum output retries",
            })
            return report.model_copy(update={"results": [result], "passed_cases": 0, "failed_cases": 1})
        return report

    monkeypatch.setattr("data_quality_agent.evaluation.runner.evaluate_cases", run_case)
    result = evaluate_comparison(["first", "second", "third"], scenario_ids=["healthy-orders"])
    assert called == ["first", "second", "third"]
    assert len(result.reports) == 3
    assert result.error is None
    assert result.reports[0].failed_cases == 1
    with pytest.raises(ValueError, match="three distinct models"):
        evaluate_comparison(["a", "b", "c", "d"], scenario_ids=["healthy-orders"])
    with pytest.raises(ValueError, match="distinct models"):
        evaluate_comparison(["a", "a"], scenario_ids=["healthy-orders"])


def test_comparison_stops_remaining_cases_after_execution_error(monkeypatch: pytest.MonkeyPatch) -> None:
    called = []

    def fail_run(service, scenario, **kwargs):
        called.append(scenario)
        raise ValueError("modelo indisponível")

    monkeypatch.setattr("data_quality_agent.service.PipelineService.run", fail_run)
    comparison = evaluate_comparison(["openai:first", "openai:second"])
    assert len(called) == 1
    assert len(comparison.reports) == 1
    assert len(comparison.reports[0].results) == 1
    assert "modelo indisponível" in comparison.error


def test_agent_execution_failure_is_a_failed_case_and_evaluation_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy_case = next(case for case in load_cases() if case.scenario_id == "healthy-orders")
    second_case = healthy_case.model_copy(update={"scenario_id": "healthy-orders-second"})
    monkeypatch.setattr(
        "data_quality_agent.evaluation.runner.load_cases",
        lambda: [healthy_case, second_case],
    )
    original_run = PipelineService.run
    calls = 0

    def fail_first_run(service, scenario, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AgentExecutionError("failed-run", "invalid agent output")
        return original_run(service, scenario, **kwargs)

    monkeypatch.setattr(PipelineService, "run", fail_first_run)
    report = evaluate_cases(with_agents=True, model="openai:test-model", workdir=tmp_path)

    assert calls == 2
    assert report.failed_cases == 1
    assert report.results[0].error_type == "AgentExecutionError"
    assert report.results[1].passed


def test_agent_failure_waits_for_actions_and_includes_retry_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = next(case for case in load_cases() if case.scenario_id == "orders-few-invalid")
    original_run = PipelineService.run
    waited: list[tuple[str, float]] = []

    def fail_after_recording_retry(service, scenario, **kwargs):
        run = original_run(service, scenario)
        workflow = service.incidents.get_for_run(run.run_id)
        assert workflow is not None
        session_id = "evaluation-error-session"
        service.incidents.start_session(session_id, run.run_id, "openai:test-model")
        service.incidents.append_step(
            session_id, "investigation", "validation_retry", "Use row_quality_violation.",
        )
        raise AgentExecutionError(run.run_id, "UnexpectedModelBehavior: output retries exhausted")

    def wait_for_actions(service, incident_id: str, *, timeout: float) -> None:
        waited.append((incident_id, timeout))

    monkeypatch.setattr(PipelineService, "run", fail_after_recording_retry)
    monkeypatch.setattr(PipelineService, "wait_for_background_actions", wait_for_actions)
    report = evaluate_cases(
        with_agents=True, model="openai:test-model", scenario_ids=[case.scenario_id], workdir=tmp_path,
    )

    [result] = report.results
    assert result.error_type == "AgentExecutionError"
    assert waited and waited[0][1] >= 240
    assert [
        (diagnostic.agent, diagnostic.kind, diagnostic.message)
        for diagnostic in result.agent_diagnostics
    ] == [("investigation", "validation_retry", "Use row_quality_violation.")]


def test_cli_rejects_too_many_models(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["--model", "a", "--model", "b", "--model", "c", "--model", "d"])
    assert exit_code == 2
    assert "one to three distinct models" in capsys.readouterr().err
