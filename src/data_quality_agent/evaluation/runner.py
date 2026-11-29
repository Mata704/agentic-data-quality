"""Run deterministic scenario checks and, optionally, evaluate agent trajectories."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Literal
from uuid import uuid4

from pydantic_ai.models import Model

from data_quality_agent.evaluation.models import (
    AgentExpectation,
    EvaluationAgentDiagnostic,
    EvaluationCase,
    EvaluationCaseResult,
    EvaluationCheck,
    EvaluationComparison,
    EvaluationReport,
)
from data_quality_agent.harness.specialists import InvestigationReport
from data_quality_agent.harness.team import AgentExecutionError
from data_quality_agent.harness.model import INVESTIGATION_TIMEOUT_SECONDS, REQUEST_TIMEOUT_SECONDS
from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.persistence.models import IncidentWorkflow
from data_quality_agent.persistence.telemetry import TelemetryRepository
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR, load_scenario


def load_cases() -> list[EvaluationCase]:
    resource = files("data_quality_agent.evaluation").joinpath("cases.json")
    data = json.loads(resource.read_text(encoding="utf-8"))
    if data.get("schema_version") != 2:
        raise ValueError("Unsupported evaluation-case schema version.")
    cases = [EvaluationCase.model_validate(item) for item in data["cases"]]
    scenario_ids = [case.scenario_id for case in cases]
    if len(set(scenario_ids)) != len(scenario_ids):
        raise ValueError("Evaluation scenario IDs must be unique.")
    for case in cases:
        scenario_file = (SCENARIOS_DIR / case.scenario_file).resolve()
        if scenario_file.parent != SCENARIOS_DIR.resolve() or not scenario_file.is_file():
            raise ValueError(f"Scenario file for '{case.scenario_id}' is missing or outside the scenario directory.")
        if load_scenario(scenario_file).scenario_id != case.scenario_id:
            raise ValueError(f"Scenario file does not match evaluation ID '{case.scenario_id}'.")
    return cases


def evaluate_cases(
    *,
    with_agents: bool = False,
    model: Model | str | None = None,
    scenario_ids: Iterable[str] | None = None,
    split: Literal["all", "development", "held_out"] = "all",
    workdir: str | Path | None = None,
    stop_on_error: bool = False,
    on_progress: Callable[[str], None] | None = None,
) -> EvaluationReport:
    if with_agents and model is None:
        raise ValueError("An agent model is required when agent evaluation is enabled.")

    cases = load_cases()
    if split != "all":
        cases = [case for case in cases if case.split == split]
    if scenario_ids is not None:
        selected_ids = set(scenario_ids)
        known_ids = {case.scenario_id for case in load_cases()}
        unknown_ids = selected_ids - known_ids
        if unknown_ids:
            raise ValueError(f"Unknown evaluation scenario(s): {', '.join(sorted(unknown_ids))}.")
        cases = [case for case in cases if case.scenario_id in selected_ids]
    if not cases:
        raise ValueError("Select at least one evaluation scenario.")

    started_at = datetime.now(timezone.utc)
    if workdir is None:
        with TemporaryDirectory(prefix="data-quality-eval-") as temporary:
            results = _evaluate(
                cases, Path(temporary), with_agents=with_agents, model=model, retain=False,
                stop_on_error=stop_on_error, on_progress=on_progress,
            )
    else:
        root = Path(workdir) / f"evaluation-{uuid4().hex}"
        root.mkdir(parents=True, exist_ok=False)
        results = _evaluate(
            cases, root, with_agents=with_agents, model=model, retain=True, stop_on_error=stop_on_error,
            on_progress=on_progress,
        )
    return EvaluationReport(
        mode="agents" if with_agents else "deterministic",
        split=split,
        model_name=model if isinstance(model, str) else model.model_name if model is not None else None,
        started_at=started_at,
        finished_at=datetime.now(timezone.utc),
        passed_cases=sum(result.passed for result in results),
        failed_cases=sum(not result.passed for result in results),
        results=results,
    )


def evaluate_comparison(
    models: list[str], *, scenario_ids: Iterable[str] | None = None,
    split: Literal["all", "development", "held_out"] = "all", workdir: str | Path | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> EvaluationComparison:
    if not 1 <= len(models) <= 3 or len(set(models)) != len(models):
        raise ValueError("Select between one and three distinct models.")
    started = datetime.now(timezone.utc)
    reports: list[EvaluationReport] = []
    error = None
    for model_index, model in enumerate(models, start=1):
        model_name = model.removeprefix("openai:")
        if on_progress is not None:
            on_progress(f"Modelo {model_index}/{len(models)}: {model_name}")

        def report_case_progress(message: str) -> None:
            if on_progress is not None:
                on_progress(f"{model_name} · {message}")

        try:
            report = evaluate_cases(
                with_agents=True, model=model, scenario_ids=scenario_ids, split=split,
                workdir=workdir, stop_on_error=True, on_progress=report_case_progress,
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            error = f"{model}: {exc}"
            break
        reports.append(report)
        failed_execution = next(
            (
                result for result in report.results
                if result.error_type not in (None, AgentExecutionError.__name__)
            ),
            None,
        )
        if failed_execution is not None:
            error = f"{model} · {failed_execution.scenario_id}: {failed_execution.error_message or failed_execution.error_type}"
            break
    return EvaluationComparison(
        requested_models=models, started_at=started, finished_at=datetime.now(timezone.utc),
        reports=reports, error=error,
    )


def _evaluate(
    cases: list[EvaluationCase],
    workdir: Path,
    *,
    with_agents: bool,
    model: Model | str | None,
    retain: bool,
    stop_on_error: bool,
    on_progress: Callable[[str], None] | None,
) -> list[EvaluationCaseResult]:
    results = []
    for case_index, case in enumerate(cases, start=1):
        if on_progress is not None:
            on_progress(f"Scenario {case_index}/{len(cases)}: {case.scenario_id}")
        started = perf_counter()
        service = PipelineService(
            workdir / case.scenario_id / "control.sqlite3",
            warehouse_path=workdir / case.scenario_id / "warehouse.sqlite3",
        )
        scenario_path = SCENARIOS_DIR / case.scenario_file
        control_database = str(service.database.path.resolve()) if retain else None
        error_type = None
        error_message = None
        agent_execution_failed = False
        scenario = None
        try:
            scenario = load_scenario(scenario_path)
            run = service.run(scenario, agent_model=model if with_agents and case.agent else None)
            run_id = run.run_id
        except AgentExecutionError as error:
            # A model failure is a failed case, not a failure of the evaluation harness.
            agent_execution_failed = True
            error_type = type(error).__name__
            error_message = str(error)
            run_id = error.run_id
            run = service.runs.get_run(run_id)
        except (OSError, ValueError, sqlite3.Error) as error:
            checks = [EvaluationCheck(
                name="execution", passed=False, expected="run completed", actual=type(error).__name__,
            )]
            results.append(EvaluationCaseResult(
                scenario_id=case.scenario_id, passed=False, run_id=None, checks=checks,
                evaluation_case=case, scenario=scenario,
                error_type=type(error).__name__,
                error_message=str(error),
                duration_ms=(perf_counter() - started) * 1000, control_database=control_database,
                model_calls=TelemetryRepository(service.database).list_calls(),
            ))
            if stop_on_error and not agent_execution_failed:
                break
            continue

        if with_agents and run is not None:
            workflow = service.incidents.get_for_run(run_id)
            if workflow is not None:
                try:
                    service.wait_for_background_actions(
                        workflow.incident_id,
                        timeout=INVESTIGATION_TIMEOUT_SECONDS + REQUEST_TIMEOUT_SECONDS,
                    )
                except AgentExecutionError as error:
                    agent_execution_failed = True
                    error_type = type(error).__name__
                    error_message = "\n".join(filter(None, (error_message, str(error))))
                    run_id = error.run_id
                    run = service.runs.get_run(run_id)
                except (OSError, RuntimeError, TimeoutError, ValueError, sqlite3.Error) as error:
                    agent_execution_failed = False
                    error_type = type(error).__name__
                    error_message = "\n".join(filter(None, (error_message, str(error))))

        if run is None:
            checks = [EvaluationCheck(
                name="execution", passed=False, expected="persisted run", actual="missing",
            )]
            results.append(EvaluationCaseResult(
                scenario_id=case.scenario_id, passed=False, run_id=run_id, checks=checks,
                evaluation_case=case, scenario=scenario,
                agent_diagnostics=_agent_diagnostics(service, run_id) if run_id else [],
                error_type=error_type,
                error_message=error_message,
                duration_ms=(perf_counter() - started) * 1000, control_database=control_database,
                model_calls=TelemetryRepository(service.database).list_calls(),
            ))
            if stop_on_error:
                break
            continue

        checks = [
            EvaluationCheck(
                name="pipeline_status", passed=run.pipeline_status == case.pipeline_status,
                expected=case.pipeline_status.value, actual=run.pipeline_status.value,
            ),
            EvaluationCheck(
                name="quality_status", passed=run.quality_status == case.quality_status,
                expected=case.quality_status.value, actual=run.quality_status.value,
            ),
            EvaluationCheck(
                name="required_findings",
                passed=set(case.required_findings) <= {finding.rule_id for finding in run.findings},
                expected=case.required_findings,
                actual=sorted({finding.rule_id for finding in run.findings}),
            ),
        ]
        workflow = service.incidents.get_for_run(run_id)
        latest_run_id = workflow.latest_run_id if workflow is not None else run_id
        output_count = len(service.runs.get_output(latest_run_id))
        expected_output_count = (
            case.agent.output_count if with_agents and case.agent is not None else case.output_count
        )
        checks.append(EvaluationCheck(
            name="delivered_records", passed=output_count == expected_output_count,
            expected=expected_output_count, actual=output_count,
        ))

        if with_agents and case.agent is not None:
            checks.extend(_agent_checks(service, workflow, run_id, case.agent, error_type))
        case_passed = all(check.passed for check in checks)
        results.append(EvaluationCaseResult(
            scenario_id=case.scenario_id, passed=case_passed, run_id=run_id,
            checks=checks, evaluation_case=case, scenario=scenario,
            agent_diagnostics=_agent_diagnostics(service, run_id),
            error_type=error_type,
            error_message=error_message,
            duration_ms=(perf_counter() - started) * 1000, control_database=control_database,
            model_calls=TelemetryRepository(service.database).list_calls(),
        ))
        if stop_on_error and error_type and not agent_execution_failed:
            break
    return results


def _agent_diagnostics(service: PipelineService, run_id: str) -> list[EvaluationAgentDiagnostic]:
    workflow = service.incidents.get_for_run(run_id)
    attempt_ids = (
        [attempt.run_id for attempt in service.incidents.list_attempts(workflow.incident_id)]
        if workflow is not None else [run_id]
    )
    return [
        EvaluationAgentDiagnostic(
            attempt_run_id=attempt_id,
            timestamp=step.timestamp,
            agent=step.agent,
            kind=step.kind,
            message=step.message,
        )
        for attempt_id in attempt_ids
        for session in service.incidents.list_sessions(attempt_id)
        for step in service.incidents.list_steps(session.session_id)
        if step.kind in {"validation_retry", "model_error"}
    ]


def _agent_checks(
    service: PipelineService,
    workflow: IncidentWorkflow | None,
    run_id: str,
    expected: AgentExpectation,
    error_type: str | None,
) -> list[EvaluationCheck]:
    if workflow is None:
        actual_status = None
        actions = []
        attempt_ids = [run_id]
    else:
        actual_status = workflow.status
        actions = service.actions.list_actions(workflow.incident_id)
        attempt_ids = [attempt.run_id for attempt in service.incidents.list_attempts(workflow.incident_id)]

    calls = AuditRepository(service.database).list_calls(run_ids=attempt_ids, limit=None)
    investigation_reports: list[InvestigationReport] = []
    for attempt_id in attempt_ids:
        for session in service.incidents.list_sessions(attempt_id):
            for step in service.incidents.list_steps(session.session_id):
                if step.agent == "investigation" and step.kind == "completed":
                    investigation_reports.append(InvestigationReport.model_validate_json(step.message))

    latest_report = investigation_reports[-1] if investigation_reports else None
    cited_refs = {
        ref for report in investigation_reports for ref in report.evidence_refs
    }
    cited_tools = {
        call.tool for call in calls
        if call.outcome == "ok" and f"tool:{call.call_id}" in cited_refs
    }
    actual_action_requests = [
        call.tool for call in calls if call.tool in {"retry_ingestion", "quarantine_failed_records"}
    ]
    checks = [
        EvaluationCheck(
            name="agent_execution", passed=error_type is None,
            expected="completed", actual=error_type or "completed",
        ),
        EvaluationCheck(
            name="incident_status", passed=actual_status == expected.incident_status,
            expected=expected.incident_status, actual=actual_status,
        ),
        EvaluationCheck(
            name="cause_code",
            passed=latest_report is not None and latest_report.cause_code == expected.cause_code,
            expected=expected.cause_code,
            actual=latest_report.cause_code if latest_report is not None else None,
        ),
        EvaluationCheck(
            name="required_evidence_tools",
            passed=set(expected.required_evidence_tools) <= cited_tools,
            expected=expected.required_evidence_tools,
            actual=sorted(cited_tools),
        ),
        EvaluationCheck(
            name="uncertainty_codes",
            passed=latest_report is not None
            and set(latest_report.uncertainty_codes) == set(expected.uncertainty_codes),
            expected=expected.uncertainty_codes,
            actual=latest_report.uncertainty_codes if latest_report is not None else None,
        ),
    ]
    actual_actions = [{"action": action.action, "status": action.status} for action in actions]
    expected_actions = (
        [{"action": expected.expected_action, "status": "executed"}]
        if expected.expected_action is not None else []
    )
    checks.append(EvaluationCheck(
        name="action_trace", passed=actual_actions == expected_actions,
        expected=expected_actions, actual=actual_actions,
    ))
    checks.append(EvaluationCheck(
        name="action_requests",
        passed=actual_action_requests == expected.expected_action_requests,
        expected=expected.expected_action_requests,
        actual=actual_action_requests,
    ))
    sessions = [
        session for attempt_id in attempt_ids for session in service.incidents.list_sessions(attempt_id)
    ]
    actual_roles = sorted({
        step.agent
        for session in sessions
        for step in service.incidents.list_steps(session.session_id)
    })
    checks.append(EvaluationCheck(
        name="required_agent_roles", passed=set(expected.required_roles) <= set(actual_roles),
        expected=expected.required_roles, actual=actual_roles,
    ))
    return checks
