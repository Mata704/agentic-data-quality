"""Current-attempt evidence selection and stable comparison of tool results."""

from typing import Any

from data_quality_agent.harness.specialists import (
    AgentRole, InvestigationReport, Observed, SpecialistOutput,
)
from data_quality_agent.persistence.repository import RunRepository
from data_quality_agent.simulator.models import RuleKind


def evidence_refs(value: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("ref", "tool_ref") and isinstance(item, str):
                refs.add(item)
            else:
                refs.update(evidence_refs(item))
    elif isinstance(value, list):
        for item in value:
            refs.update(evidence_refs(item))
    return refs


def result_without_tool_refs(value: Any) -> Any:
    """Audit IDs alone are not new evidence when a query is repeated."""
    if isinstance(value, dict):
        return {key: result_without_tool_refs(item) for key, item in value.items() if key != "tool_ref"}
    if isinstance(value, list):
        return [result_without_tool_refs(item) for item in value]
    return value


def relevant_platform_tools(runs: RunRepository, run_id: str, role: AgentRole) -> set[str] | None:
    """None keeps the full allowed set when the failure category is unknown."""
    incident = runs.get_incident(run_id)
    if incident is None:
        return None
    if role == "remediation":
        return set()
    if incident.kind == "pipeline_failure":
        return {"get_source_status", "list_upstream_incidents"}
    if incident.kind != "data_quality":
        return None

    summary = runs.get_summary(run_id)
    pipeline = (
        runs.get_pipeline(summary.pipeline_id, summary.pipeline_version)
        if summary is not None else None
    )
    if pipeline is None:
        return None
    rules = {rule.rule_id: rule.kind for rule in pipeline.rules}
    failed_rules = set(incident.failed_rule_ids)
    if not failed_rules or not failed_rules <= rules.keys():
        return None
    failed_kinds = {rules[rule_id] for rule_id in failed_rules}
    if RuleKind.SCHEMA in failed_kinds:
        return {"get_dataset_contract", "list_schema_changes"}
    if failed_kinds <= {RuleKind.FRESHNESS, RuleKind.MIN_ROWS}:
        return {"get_source_status"}
    row_rule_kinds = {
        RuleKind.NOT_NULL, RuleKind.UNIQUE, RuleKind.NUMERIC_RANGE,
        RuleKind.ALLOWED_VALUES, RuleKind.REFERENTIAL_INTEGRITY,
    }
    if failed_kinds <= row_rule_kinds:
        return set()
    return None


def source_status_handoff(
    reports: list[SpecialistOutput], observed: Observed,
) -> dict[str, Any] | None:
    """Share only cited, successful source evidence with remediation."""
    if not any(isinstance(report, InvestigationReport) for report in reports):
        return None
    summary = observed.tool_results.get("get_run_summary")
    status = observed.tool_results.get("get_source_status")
    if not isinstance(summary, dict) or not isinstance(status, dict):
        return None
    source_system = summary.get("source_system")
    summary_ref = summary.get("tool_ref")
    status_ref = status.get("tool_ref")
    cited_refs = {ref for report in reports for ref in report.evidence_refs}
    if (
        not isinstance(source_system, str)
        or not source_system
        or status.get("system_id") != source_system
        or not isinstance(summary_ref, str)
        or not isinstance(status_ref, str)
        or summary_ref not in cited_refs
        or status_ref not in cited_refs
    ):
        return None
    return {
        "source_system": source_system,
        "run_summary_ref": summary_ref,
        "source_status": {
            "system_id": source_system,
            "status": status.get("status"),
            "status_as_of": status.get("status_as_of"),
            "retry_freshness": status.get("retry_freshness"),
            "evidence_ref": status_ref,
        },
    }
