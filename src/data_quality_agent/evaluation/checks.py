"""Deterministic acceptance checks and diagnostics for persisted agent trajectories."""

from __future__ import annotations

from typing import TYPE_CHECKING

from data_quality_agent.evaluation.models import (
    AgentExpectation, EvaluationAgentDiagnostic, EvaluationCheck,
)
from data_quality_agent.harness.specialists import InvestigationReport
from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.persistence.models import IncidentWorkflow

if TYPE_CHECKING:
    from data_quality_agent.service import PipelineService


def agent_diagnostics(service: PipelineService, run_id: str) -> list[EvaluationAgentDiagnostic]:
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


def agent_checks(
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
    cited_refs = {ref for report in investigation_reports for ref in report.evidence_refs}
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
