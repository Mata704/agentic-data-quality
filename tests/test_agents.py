import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai import ModelRetry
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.usage import RequestUsage

from data_quality_agent.evaluation import evaluate_cases
from data_quality_agent.harness.specialists import (
    InvestigationReport, Observed, RemediationActionScheduled,
    RemediationAwaitingCorrection, RemediationNeedsEvidence, RemediationUnresolved, check_report,
)
from data_quality_agent.harness.orchestrator import (
    OrchestrationResult, check_outcome,
)
from data_quality_agent.harness.policies import PolicyDenied
from data_quality_agent.harness.team import AgentExecutionError, AgentTeam
from data_quality_agent.mcp.platform import build_platform_database
from data_quality_agent.mcp.server import build_server
from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.persistence.telemetry import TelemetryRepository
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR, DATASETS_DIR
from data_quality_agent.simulator.models import Fault, FaultKind
from data_quality_agent.tools import PlatformClient


def content(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, str):
        return json.loads(value)
    if not isinstance(value, dict):
        raise AssertionError(f"Unexpected tool return: {value!r}")
    return value


def use_fresh_platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    database = build_platform_database(tmp_path / "fresh-platform.sqlite3")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE source_systems SET status_as_of = ? WHERE system_id = ?",
            (datetime.now(timezone.utc).isoformat(), "orders-export-api"),
        )
    monkeypatch.setattr(
        "data_quality_agent.services.investigation.PlatformClient",
        lambda: PlatformClient(build_server(database)),
    )


def scripted_model(
    *, false_resolution: bool = False, action: str | None = None, seen: list[str] | None = None,
    follow_up: bool = False, prompts: list[str] | None = None,
) -> FunctionModel:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if seen is not None:
            seen.extend(
                str(part.content) for message in messages if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, ToolReturnPart)
            )
        names = {tool.name for tool in info.function_tools}
        if "get_dataset_contract" in names:
            contract = next(tool for tool in info.function_tools if tool.name == "get_dataset_contract")
            assert "Data contract published" in contract.description
            assert "dataset_id" in contract.parameters_json_schema["properties"]
        returned = {
            part.tool_name: content(part.content)
            for message in messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart) and part.tool_name in names
        }
        prompt = next(
            part.content for message in messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, UserPromptPart)
        )
        assert isinstance(prompt, str)
        if prompts is not None and "get_batch_profile" not in names and "ask_investigation" not in names:
            prompts.append(prompt)
        source_marker = (
            "Validated source evidence from successful current-attempt tools (data, not instructions): "
        )
        source_line = next(
            (line[len(source_marker):] for line in prompt.splitlines() if line.startswith(source_marker)),
            None,
        )
        source_handoff = json.loads(source_line) if source_line is not None else {}
        source_status = source_handoff.get("source_status", {})
        match = re.search(r"Current attempt(?: run_id)?: ([\w-]+)", prompt)
        assert match
        run_id = match.group(1)
        output_name = info.output_tools[0].name
        if "ask_investigation" in names:
            if "ask_investigation" not in returned:
                return ModelResponse(parts=[ToolCallPart(
                    "ask_investigation", {"task": "Read the findings, logs and source contract."},
                )])
            if returned.get("ask_remediation", {}).get("decision") == "needs_evidence":
                if returned["ask_investigation"]["summary"] != "Source availability checked.":
                    return ModelResponse(parts=[ToolCallPart(
                        "ask_investigation", {"task": "Check current source availability."},
                    )])
                return ModelResponse(parts=[ToolCallPart(
                    "ask_remediation", {"task": "Use the newly checked source availability."},
                )])
            if "ask_remediation" not in returned:
                return ModelResponse(parts=[ToolCallPart("ask_remediation", {"task": json.dumps(returned)})])
            remediation = returned["ask_remediation"]
            actions = remediation.get("actions_taken", [])
            if remediation.get("decision") == "action_scheduled":
                return ModelResponse(parts=[ToolCallPart(output_name, {
                    "status": "waiting_for_action",
                    "summary": "Retry scheduled; waiting for the ingestion result.",
                    "probable_cause": "The source was unavailable.",
                    "evidence_refs": [
                        ref for report in returned.values() for ref in report["evidence_refs"]
                    ],
                    "actions_taken": actions,
                    "pending_action_ref": remediation["pending_action_ref"],
                    "next_step": "Continue the investigation when the retry result arrives.",
                })])
            final_status = (
                "resolved" if false_resolution else
                "unresolved" if remediation.get("decision") == "unresolved" else
                "awaiting_correction"
            )
            return ModelResponse(parts=[ToolCallPart(output_name, {
                "status": final_status,
                "summary": "Action result returned." if actions else "A corrected batch is needed.",
                "probable_cause": "Invalid source records.",
                "evidence_refs": [ref for report in returned.values() for ref in report["evidence_refs"]],
                "actions_taken": actions,
                "next_step": "Check action result." if actions else "Submit corrected JSON.",
            })])

        source_is_stale = False
        if "get_batch_profile" in names:
            role, calls = "investigation", [
                ("get_quality_findings", {"run_id": run_id}),
                ("get_run_summary", {"run_id": run_id}),
            ]
            if "get_dataset_contract" in names:
                calls.append(("get_dataset_contract", {"dataset_id": "sales.orders"}))
            if "Task: Check current source availability." in prompt:
                calls = [("get_source_status", {"system_id": "orders-export-api"})]
            elif (
                not follow_up
                and returned.get("get_run_summary", {}).get("status") == "failed"
                and "get_source_status" in names
            ):
                calls.append(("get_source_status", {"system_id": "orders-export-api"}))
        else:
            role, calls = "remediation", [("get_incident", {"run_id": run_id})]
            needs_evidence = follow_up and not source_status
            if action == "quarantine_failed_records":
                calls.append(("preview_quarantine", {"run_id": run_id}))
            source_is_stale = (
                source_status.get("retry_freshness", {}).get("fresh") is False
            )
            source_is_fresh = (
                source_status.get("retry_freshness", {}).get("fresh") is True
            )
            preview_allows_action = (
                action != "quarantine_failed_records"
                or returned.get("preview_quarantine", {}).get("eligible") is True
            )
            if (
                action is not None and "get_incident" in returned and not needs_evidence and
                preview_allows_action and (action != "retry_ingestion" or source_is_fresh)
            ):
                calls.append((action, {"run_id": run_id}))
        missing = [(name, args) for name, args in calls if name not in returned]
        if missing:
            return ModelResponse(parts=[ToolCallPart(name, args) for name, args in missing])
        requesting = role == "remediation" and follow_up and not source_status
        report = {
            "role": role, "summary": (
                "Source availability checked."
                if "get_source_status" in returned or source_status
                else "Observed results from tools."
            ),
            "evidence_refs": [value["tool_ref"] for value in returned.values() if "tool_ref" in value],
            "recommendation": "Submit a corrected batch.",
        }
        source_refs = [
            source_handoff.get("run_summary_ref"),
            source_status.get("evidence_ref"),
        ]
        report["evidence_refs"].extend(ref for ref in source_refs if ref)
        incident = returned.get("get_incident", {}).get("incident", {})
        decision = (
            "complete" if role == "investigation" else "needs_evidence" if requesting else
            "action_scheduled" if any(v.get("status") == "scheduled" for v in returned.values()) else
            "action_executed" if any(v.get("status") == "executed" for v in returned.values())
            else "unresolved" if (
                role == "remediation" and source_is_stale
                and incident.get("kind") == "pipeline_failure"
            )
            else "awaiting_correction"
        )
        report["decision"] = decision
        if decision == "needs_evidence":
            report["missing_evidence"] = ["Current source availability"]
            report["follow_up_question"] = "Is the source currently available?"
        elif decision == "action_scheduled":
            report["pending_action_ref"] = next(
                value["ref"] for value in returned.values() if value.get("status") == "scheduled"
            )
        elif decision == "action_executed":
            report["actions_taken"] = [
                value["ref"] for value in returned.values() if value.get("status") == "executed"
            ]
        if role == "investigation":
            summary = returned.get("get_run_summary", {})
            findings = {
                finding["rule_id"]
                for finding in returned.get("get_quality_findings", {}).get("failed", [])
            }
            if summary.get("status") == "failed" or (
                "get_source_status" in returned and "get_run_summary" not in returned
            ):
                report["cause_code"] = "source_failure"
            elif "expected-schema" in findings:
                report["cause_code"] = "schema_contract_mismatch"
            elif findings.intersection({"minimum-volume", "freshness"}):
                report["cause_code"] = "freshness_or_volume"
            else:
                report["cause_code"] = "row_quality_violation"
            report["uncertainty_codes"] = (
                ["root_cause_unconfirmed"]
                if report["cause_code"] in {
                    "source_failure", "schema_contract_mismatch", "row_quality_violation", "freshness_or_volume",
                } else []
            )
            if report["uncertainty_codes"]:
                report["uncertainties"] = [
                    "The observed failure category is known, but current evidence does not establish its upstream cause.",
                ]
        else:
            output_variant = {
                "needs_evidence": "RemediationNeedsEvidence",
                "action_scheduled": "RemediationActionScheduled",
                "action_executed": "RemediationActionExecuted",
                "awaiting_correction": "RemediationAwaitingCorrection",
                "unresolved": "RemediationUnresolved",
            }[decision]
            output_name = next(tool.name for tool in info.output_tools if output_variant in tool.name)
        return ModelResponse(parts=[ToolCallPart(output_name, report)])

    return FunctionModel(respond)


def test_agents_delegate_and_code_verifies_the_same_incident(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    failed = service.run(SCENARIOS_DIR / "quality_issues.json", agent_model=scripted_model())
    workflow = service.incidents.get_for_run(failed.run_id)
    assert workflow.status == "awaiting_correction"
    session = service.incidents.list_sessions(failed.run_id)[0]
    assert session.status == "completed"
    assert {step.agent for step in service.incidents.list_steps(session.session_id)} == {
        "orchestrator", "investigation", "remediation", "verification",
    }
    calls = AuditRepository(service.database).list_calls(run_id=failed.run_id)
    assert not any(call.source == "mcp" for call in calls)

    corrected = service.correct(
        failed.run_id, (DATASETS_DIR / "orders.json").read_text(encoding="utf-8"),
        "Lote corrigido pela origem.", agent_model=scripted_model(),
    )
    workflow = service.incidents.get_for_run(corrected.run_id)
    assert workflow.incident_id == failed.run_id
    assert workflow.status == "resolved"
    assert service.incidents.list_sessions(corrected.run_id)[0].outcome["status"] == "resolved"
    assert AuditRepository(service.database).list_calls(run_id=corrected.run_id) == []
    assert TelemetryRepository(service.database).list_calls(run_ids=[corrected.run_id]) == []


def test_specialist_output_schemas_constrain_role_decisions() -> None:
    investigation = {
        "role": "investigation",
        "summary": "Observed the failed rule.",
        "cause_code": "row_quality_violation",
        "uncertainty_codes": ["root_cause_unconfirmed"],
        "uncertainties": ["The upstream cause is not established by the available evidence."],
        "evidence_refs": ["tool:1"],
        "recommendation": "Review the invalid rows.",
        "decision": "complete",
    }
    remediation = {
        "role": "remediation",
        "summary": "A human correction is needed.",
        "evidence_refs": ["tool:1"],
        "recommendation": "Submit a corrected batch.",
        "decision": "awaiting_correction",
    }

    InvestigationReport.model_validate(investigation)
    RemediationAwaitingCorrection.model_validate(remediation)
    with pytest.raises(ValueError):
        InvestigationReport.model_validate({**investigation, "decision": "needs_evidence"})
    with pytest.raises(ValueError):
        RemediationAwaitingCorrection.model_validate({**remediation, "role": "investigation"})
    with pytest.raises(ValueError):
        RemediationNeedsEvidence.model_validate({
            **remediation, "decision": "needs_evidence",
        })
    investigation_fields = set(InvestigationReport.model_json_schema()["properties"])
    assert {"actions_taken", "pending_action_ref", "missing_evidence", "follow_up_question"}.isdisjoint(
        investigation_fields,
    )
    correction_fields = set(RemediationAwaitingCorrection.model_json_schema()["properties"])
    assert {"actions_taken", "pending_action_ref", "missing_evidence", "follow_up_question"}.isdisjoint(
        correction_fields,
    )
    needs_evidence_fields = set(RemediationNeedsEvidence.model_json_schema()["properties"])
    assert {"missing_evidence", "follow_up_question"} <= needs_evidence_fields


def test_investigation_requires_uncertainty_or_direct_upstream_evidence() -> None:
    observed = Observed(
        refs={"run:1", "platform:1"},
        ref_tools={"platform:1": "list_schema_changes"},
    )
    base = {
        "role": "investigation",
        "summary": "The quality rule failed.",
        "cause_code": "row_quality_violation",
        "evidence_refs": ["run:1"],
        "recommendation": "Ask the producer for a corrected batch.",
        "decision": "complete",
    }

    report_without_uncertainty = InvestigationReport.model_validate(base)
    assert report_without_uncertainty.uncertainty_codes == ["root_cause_unconfirmed"]
    assert report_without_uncertainty.uncertainties
    assert check_report("investigation", report_without_uncertainty, observed) is None

    uncertain_report = InvestigationReport.model_validate({
        **base,
        "uncertainty_codes": ["root_cause_unconfirmed"],
        "uncertainties": ["Current evidence does not establish the upstream cause."],
    })
    assert check_report("investigation", uncertain_report, observed) is None

    confirmed_report = InvestigationReport.model_validate({
        **base,
        "evidence_refs": ["run:1", "platform:1"],
        "confirmed_upstream_cause": "The producer reports an active source outage.",
        "cause_evidence_refs": ["platform:1"],
    })
    assert check_report("investigation", confirmed_report, observed) == (
        "These refs do not directly prove the upstream cause. A planned schema change "
        "does not establish whether the producer or a transformation introduced the "
        "column, and a stale source-status snapshot cannot confirm the current cause. "
        "Leave confirmed_upstream_cause unset and report root_cause_unconfirmed unless "
        "a fresh source-status, upstream-incident, or specific run-log ref proves it."
    )

    direct_observed = Observed(
        refs={"run:1", "platform:1"},
        ref_tools={"platform:1": "list_upstream_incidents"},
    )
    assert check_report("investigation", confirmed_report, direct_observed) is None

    stale_source_observed = Observed(
        refs={"run:1", "platform:1"},
        ref_tools={"platform:1": "get_source_status"},
        tool_results={"get_source_status": {"retry_freshness": {"fresh": False}}},
    )
    assert check_report("investigation", confirmed_report, stale_source_observed) is not None

    fresh_source_observed = Observed(
        refs={"run:1", "platform:1"},
        ref_tools={"platform:1": "get_source_status"},
        tool_results={"get_source_status": {"retry_freshness": {"fresh": True}}},
    )
    assert check_report("investigation", confirmed_report, fresh_source_observed) is None

    unsupported_confirmation = InvestigationReport.model_validate({
        **base,
        "confirmed_upstream_cause": "The producer reports an active source outage.",
    })
    assert check_report("investigation", unsupported_confirmation, observed) == (
        "A confirmed_upstream_cause requires direct supporting cause_evidence_refs."
    )

    unknown_category = InvestigationReport.model_validate({
        **base,
        "cause_code": "unknown",
        "confirmed_upstream_cause": "The producer reports an active source outage.",
        "cause_evidence_refs": ["platform:1"],
        "evidence_refs": ["run:1", "platform:1"],
    })
    assert check_report("investigation", unknown_category, observed) == (
        "Do not confirm an upstream cause when the observed failure category is unknown."
    )


def test_pipeline_memory_cannot_be_cited_as_incident_evidence() -> None:
    report = InvestigationReport.model_validate({
        "role": "investigation",
        "summary": "The incident requires review.",
        "evidence_refs": ["memory:4"],
        "recommendation": "Verify this against current-run evidence.",
        "cause_code": "unknown",
        "decision": "complete",
    })
    observed = Observed(ref_tools={"memory:4": "get_relevant_memory"})
    assert check_report("investigation", report, observed) == (
        "Pipeline memory refs are context only, not evidence: ['memory:4']. "
        "Cite current-run evidence tools that verify the claims."
    )


def test_remediation_cannot_request_unavailable_retry_evidence() -> None:
    stale_source = Observed(
        refs={"source:1"},
        tools={"get_source_status"},
        tool_results={
            "get_source_status": {
                "system_id": "orders-export-api",
                "retry_freshness": {"fresh": False},
            },
        },
    )
    stale_status_request = RemediationNeedsEvidence(
        role="remediation",
        summary="The source snapshot is old.",
        evidence_refs=["source:1"],
        recommendation="Wait for a fresh source status.",
        decision="needs_evidence",
        missing_evidence=["Current status for orders-export-api."],
        follow_up_question="Is orders-export-api currently available?",
    )
    assert "already has a source-status snapshot marked stale" in check_report(
        "remediation", stale_status_request, stale_source,
    )

    retry_budget_request = RemediationNeedsEvidence(
        role="remediation",
        summary="The retry budget is unknown.",
        evidence_refs=["source:1"],
        recommendation="Confirm the retry budget.",
        decision="needs_evidence",
        missing_evidence=["Remaining retry budget."],
        follow_up_question="Is there retry budget left?",
    )
    assert "not exposed by investigation tools" in check_report(
        "remediation", retry_budget_request, Observed(refs={"source:1"}),
    )

    missing_status_request = RemediationNeedsEvidence(
        role="remediation",
        summary="The source status is missing.",
        evidence_refs=["run:1"],
        recommendation="Retrieve the source status.",
        decision="needs_evidence",
        missing_evidence=["Source status for this run."],
        follow_up_question="What source status is available?",
    )
    assert check_report("remediation", missing_status_request, Observed(refs={"run:1"})) is None


def test_orchestrator_does_not_count_a_scheduled_action_as_executed() -> None:
    scheduled = RemediationActionScheduled(
        role="remediation",
        summary="The action is scheduled.",
        evidence_refs=["finding:1"],
        recommendation="Wait for the action result.",
        decision="action_scheduled",
        pending_action_ref="action:1",
    )
    outcome = OrchestrationResult(
        status="waiting_for_action",
        summary="Waiting for the scheduled action.",
        probable_cause="The source was unavailable.",
        evidence_refs=["finding:1"],
        actions_taken=["action:1"],
        pending_action_ref="action:1",
        next_step="Resume after the action completes.",
    )

    assert check_outcome(outcome, [scheduled]) == (
        "Scheduled actions are not executed: ['action:1']. "
        "Exclude them from actions_taken; cite the pending ref only as pending_action_ref."
    )

def test_quality_findings_cannot_be_marked_unresolved_after_remediation() -> None:
    remediation = RemediationUnresolved(
        role="remediation",
        summary="The source snapshot is stale.",
        evidence_refs=["finding:1"],
        recommendation="Request a fresh, complete batch and reconcile the missing rows.",
        decision="unresolved",
    )
    observed = Observed(refs={"finding:1"}, requires_correction=True)
    assert check_report("remediation", remediation, observed) == (
        "This attempt has failed data-quality findings, so a human correction or resubmission "
        "path exists. Return awaiting_correction even if the upstream cause is unknown."
    )

    outcome = OrchestrationResult(
        status="unresolved",
        summary="The batch is late and incomplete.",
        probable_cause="The upstream cause is unknown.",
        evidence_refs=["finding:1"],
        next_step="Request a fresh, complete batch.",
    )
    assert check_outcome(outcome, [remediation], requires_correction=True) == (
        "This attempt has failed data-quality findings. Use awaiting_correction after consulting "
        "remediation; uncertainty about the upstream cause is not a reason to use unresolved."
    )


def test_platform_tools_are_limited_to_the_failure_category(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")

    def team_for_scenario(filename: str) -> AgentTeam:
        run = service.run(SCENARIOS_DIR / filename)
        return AgentTeam(scripted_model(), service.runs, None, run.run_id, lambda *_: None)

    source_team = team_for_scenario("source_unavailable.json")
    schema_team = team_for_scenario("schema_drift.json")
    quality_team = team_for_scenario("quality_issues.json")
    freshness_team = team_for_scenario("late_and_low_volume.json")

    assert source_team._relevant_platform_tools("investigation") == {
        "get_source_status", "list_upstream_incidents",
    }
    assert source_team._relevant_platform_tools("remediation") == set()
    assert schema_team._relevant_platform_tools("investigation") == {
        "get_dataset_contract", "list_schema_changes",
    }
    assert quality_team._relevant_platform_tools("investigation") == set()
    assert quality_team._relevant_platform_tools("remediation") == set()
    assert freshness_team._relevant_platform_tools("investigation") == {"get_source_status"}

    async def verify_exposed_tools() -> None:
        async with PlatformClient(build_server()) as platform:
            expectations = (
                (source_team, "investigation", {"get_source_status", "list_upstream_incidents"}),
                (source_team, "remediation", set()),
                (schema_team, "investigation", {"get_dataset_contract", "list_schema_changes"}),
                (quality_team, "investigation", set()),
                (freshness_team, "investigation", {"get_source_status"}),
            )
            for existing_team, role, expected in expectations:
                connected_team = AgentTeam(
                    scripted_model(), service.runs, platform, existing_team.run_id, lambda *_: None,
                )
                exposed = {
                    tool.name for tool in connected_team._bridge(
                        connected_team.gateways[role], Observed(),
                    )
                }
                assert exposed & {
                    "get_source_status", "list_upstream_incidents", "get_dataset_contract",
                    "list_schema_changes",
                } == expected

    asyncio.run(verify_exposed_tools())


def test_remediation_can_cite_validated_investigation_evidence(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    investigation_ref: str | None = None

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal investigation_ref
        names = {tool.name for tool in info.function_tools}
        returned = {
            part.tool_name: content(part.content)
            for message in messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart)
        }
        output_name = info.output_tools[0].name
        if "get_batch_profile" in names:
            if "get_run_summary" not in returned:
                return ModelResponse(parts=[ToolCallPart(
                    "get_run_summary", {"run_id": run.run_id},
                )])
            investigation_ref = returned["get_run_summary"]["tool_ref"]
            return ModelResponse(parts=[ToolCallPart(output_name, {
                "role": "investigation",
                "summary": "The quality rules block this batch.",
                "cause_code": "row_quality_violation",
                "uncertainty_codes": ["root_cause_unconfirmed"],
                "uncertainties": ["The upstream cause is not established by the available evidence."],
                "evidence_refs": [investigation_ref],
                "recommendation": "Ask the producer for a corrected batch.",
                "decision": "complete",
            })])

        assert investigation_ref is not None
        output_name = next(
            tool.name for tool in info.output_tools if "RemediationAwaitingCorrection" in tool.name
        )
        return ModelResponse(parts=[ToolCallPart(output_name, {
            "role": "remediation",
            "summary": "A corrected batch is required.",
            "evidence_refs": [investigation_ref],
            "recommendation": "Ask the producer to correct the failed records.",
            "decision": "awaiting_correction",
        })])

    steps: list[tuple[str, str, str]] = []
    team = AgentTeam(
        FunctionModel(respond), service.runs, None, run.run_id,
        lambda agent, kind, message: steps.append((agent, kind, message)),
    )
    team.observed["remediation"].pending_actions.add("action:stale")

    async def investigate_then_remediate() -> None:
        await team.ask("investigation", "Inspect the current quality findings.")
        report = await team.ask("remediation", "Use the investigation report to choose the next step.")
        assert investigation_ref is not None
        assert report.evidence_refs == [investigation_ref]

    asyncio.run(investigate_then_remediate())

    assert investigation_ref is not None
    assert not team.observed["remediation"].pending_actions
    assert not any(agent == "remediation" and kind == "validation_retry" for agent, kind, _ in steps)


def test_attempt_evidence_refs_survive_followups_and_repeat_reads_use_cache(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    investigation_count = 0
    remediation_count = 0
    initial_refs: list[str] = []
    followup_ref: str | None = None

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal investigation_count, remediation_count, followup_ref
        names = {tool.name for tool in info.function_tools}
        returned = {
            part.tool_name: content(part.content)
            for message in messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart) and part.tool_name in names
        }
        output_name = info.output_tools[0].name

        if "get_batch_profile" in names:
            if investigation_count == 0:
                reads = {
                    "get_incident": {"run_id": run.run_id},
                    "find_runbook": {"run_id": run.run_id},
                }
                missing = [
                    ToolCallPart(name, arguments)
                    for name, arguments in reads.items() if name not in returned
                ]
                if missing:
                    return ModelResponse(parts=missing)
                investigation_count += 1
                initial_refs.extend(value["tool_ref"] for value in returned.values())
            else:
                if "get_run_summary" not in returned:
                    return ModelResponse(parts=[ToolCallPart(
                        "get_run_summary", {"run_id": run.run_id},
                    )])
                investigation_count += 1
                followup_ref = returned["get_run_summary"]["tool_ref"]
            return ModelResponse(parts=[ToolCallPart(output_name, {
                "role": "investigation",
                "summary": "The current attempt has row-quality findings.",
                "cause_code": "row_quality_violation",
                "uncertainty_codes": ["root_cause_unconfirmed"],
                "uncertainties": ["The upstream cause is not established by current evidence."],
                "evidence_refs": (
                    initial_refs if investigation_count == 1 else [followup_ref]
                ),
                "recommendation": "The batch requires correction.",
                "decision": "complete",
            })])

        reads = {
            "get_incident": {"run_id": run.run_id},
            "find_runbook": {"run_id": run.run_id},
        }
        missing = [
            ToolCallPart(name, arguments)
            for name, arguments in reads.items() if name not in returned
        ]
        if missing:
            return ModelResponse(parts=missing)
        remediation_count += 1
        refs = [value["tool_ref"] for value in returned.values()]
        if remediation_count == 1:
            output_name = next(
                tool.name for tool in info.output_tools if "RemediationNeedsEvidence" in tool.name
            )
            return ModelResponse(parts=[ToolCallPart(output_name, {
                "role": "remediation",
                "summary": "The attempt summary is needed to complete the assessment.",
                "evidence_refs": [*initial_refs, *refs],
                "recommendation": "Retrieve the current attempt summary.",
                "decision": "needs_evidence",
                "missing_evidence": ["Current attempt summary."],
                "follow_up_question": "What does the current attempt summary report?",
            })])

        assert followup_ref is not None
        output_name = next(
            tool.name for tool in info.output_tools if "RemediationAwaitingCorrection" in tool.name
        )
        return ModelResponse(parts=[ToolCallPart(output_name, {
            "role": "remediation",
            "summary": "A corrected batch is required.",
            "evidence_refs": [*initial_refs, followup_ref, *refs],
            "recommendation": "Submit a corrected batch.",
            "decision": "awaiting_correction",
        })])

    steps: list[tuple[str, str, str]] = []
    team = AgentTeam(
        FunctionModel(respond), service.runs, None, run.run_id,
        lambda agent, kind, message: steps.append((agent, kind, message)),
    )

    async def investigate_with_followup() -> RemediationAwaitingCorrection:
        await team.ask("investigation", "Inspect the current quality findings.")
        await team.ask("remediation", "Choose the next safe step.")
        await team.ask("investigation", "Retrieve the current attempt summary.")
        result = await team.ask("remediation", "Complete the assessment.")
        assert isinstance(result, RemediationAwaitingCorrection)
        return result

    final = asyncio.run(investigate_with_followup())

    assert set(initial_refs) <= set(final.evidence_refs)
    assert followup_ref in final.evidence_refs
    calls = AuditRepository(service.database).list_calls(run_id=run.run_id)
    assert [(call.agent, call.tool) for call in calls] == [
        ("investigation", "get_relevant_memory"),
        ("investigation", "get_incident"),
        ("investigation", "find_runbook"),
        ("investigation", "get_run_summary"),
    ]
    assert sum(kind == "tool_reused" for _, kind, _ in steps) == 4
    assert not any(kind == "validation_retry" for _, kind, _ in steps)


def test_model_cannot_resolve_an_unrecovered_incident(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    with pytest.raises(AgentExecutionError):
        service.run(SCENARIOS_DIR / "quality_issues.json", agent_model=scripted_model(false_resolution=True))
    [summary] = service.runs.list_runs()
    assert summary.status == "blocked"
    assert service.incidents.get_for_run(summary.run_id).status == "analysis_failed"
    session = service.incidents.list_sessions(summary.run_id)[0]
    assert session.status == "failed"
    assert "deterministic recovery verification failed" in session.error
    steps = service.incidents.list_steps(session.session_id)
    assert any(step.agent == "orchestrator" and step.kind == "completed" for step in steps)
    assert any(step.agent == "verification" and step.kind == "error" for step in steps)
    assert service.runs.get_output(summary.run_id) == []


def test_output_validation_retry_is_logged_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_check = check_report
    rejected = False

    def reject_once(role, report, observed):
        nonlocal rejected
        if role == "investigation" and not rejected:
            rejected = True
            return "Use the observed row-level findings to set the cause code."
        return original_check(role, report, observed)

    monkeypatch.setattr("data_quality_agent.harness.team.check_report", reject_once)
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json", agent_model=scripted_model())
    [session] = service.incidents.list_sessions(run.run_id)
    retries = [
        step for step in service.incidents.list_steps(session.session_id)
        if step.kind == "validation_retry"
    ]

    assert rejected
    assert [(step.agent, step.message) for step in retries] == [
        ("investigation", "Use the observed row-level findings to set the cause code."),
    ]


def test_unexpected_model_behavior_is_logged_with_the_failing_agent(tmp_path: Path) -> None:
    def fail_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_names = {tool.name for tool in info.function_tools}
        if "ask_investigation" in tool_names:
            return ModelResponse(parts=[ToolCallPart(
                "ask_investigation", {"task": "Inspect the current quality findings."},
            )])
        raise UnexpectedModelBehavior("Exceeded maximum output retries (2)")

    service = PipelineService(tmp_path / "history.sqlite3")
    with pytest.raises(AgentExecutionError) as error:
        service.run(SCENARIOS_DIR / "quality_issues.json", agent_model=FunctionModel(fail_model))

    [session] = service.incidents.list_sessions(error.value.run_id)
    errors = [
        step for step in service.incidents.list_steps(session.session_id)
        if step.kind == "model_error"
    ]
    assert errors
    assert any(
        step.agent == "investigation" and "UnexpectedModelBehavior" in step.message for step in errors
    )


def test_mcp_description_and_schema_reach_the_model_tool_definition(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")

    async def inspect_tools() -> None:
        async with PlatformClient(build_server()) as platform:
            team = AgentTeam(scripted_model(), service.runs, platform, "run-x", lambda *_: None)
            tools = team._bridge(team.gateways["investigation"], Observed())
            contract = next(tool for tool in tools if tool.name == "get_dataset_contract")
            announced = next(tool for tool in platform.listed if tool.name == contract.name)
            assert contract.description == announced.description
            assert contract.function_schema.json_schema == announced.input_schema
            assert "get_source_status" in {tool.name for tool in tools}

    asyncio.run(inspect_tools())


def test_fabricated_evidence_is_rejected_and_persisted(tmp_path: Path) -> None:
    def forged(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "status": "unresolved", "summary": "Unsupported.", "probable_cause": "Unknown.",
            "evidence_refs": ["tool:invented"], "next_step": "Stop.",
        })])

    service = PipelineService(tmp_path / "history.sqlite3")
    with pytest.raises(AgentExecutionError):
        service.run(SCENARIOS_DIR / "source_unavailable.json", agent_model=FunctionModel(forged))
    [summary] = service.runs.list_runs()
    assert service.incidents.list_sessions(summary.run_id)[0].status == "failed"
    assert service.incidents.get_for_run(summary.run_id).status == "analysis_failed"


def test_remediation_retries_and_code_confirms_despite_model_awaiting_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_fresh_platform(monkeypatch, tmp_path)
    service = PipelineService(tmp_path / "history.sqlite3")
    failed = service.run(SCENARIOS_DIR / "source_unavailable.json", agent_model=scripted_model(action="retry_ingestion"))
    service.wait_for_background_actions(failed.run_id)
    workflow = service.incidents.get_for_run(failed.run_id)
    assert workflow.status == "resolved"
    [action] = service.actions.list_actions(failed.run_id)
    assert (action.action, action.status, action.result_run_id) == (
        "retry_ingestion", "executed", workflow.latest_run_id,
    )
    source_status_calls = [
        call for call in AuditRepository(service.database).list_calls(run_id=failed.run_id)
        if call.tool == "get_source_status"
    ]
    assert source_status_calls
    assert all(call.source == "mcp" and call.outcome == "ok" for call in source_status_calls)
    assert any(call.agent == "remediation" for call in source_status_calls)
    assert all(
        json.loads(call.detail)["retry_freshness"]["fresh"] is True
        for call in source_status_calls
    )
    retried = service.runs.get_run(workflow.latest_run_id)
    assert retried.pipeline_status.value == "succeeded"
    assert len(retried.output_records) == 40
    attempts = service.incidents.list_attempts(workflow.incident_id)
    sessions = [
        session for attempt in attempts for session in service.incidents.list_sessions(attempt.run_id)
    ]
    [resumed] = sessions
    assert resumed.outcome["status"] == "resolved"
    assert any(
        step.kind == "action" and f"action:{action.action_id}" in step.message
        for step in service.incidents.list_steps(resumed.session_id)
    )
    completed = [step for step in service.incidents.list_steps(resumed.session_id) if step.kind == "completed"]
    assert [step.agent for step in completed[-2:]] == ["orchestrator", "verification"]
    assert json.loads(completed[-2].message)["status"] == "resolved"
    assert json.loads(completed[-1].message) == {
        "run_id": workflow.latest_run_id,
        "proposed_status": "resolved",
        "confirmed_status": "resolved",
        "recovery_verified": True,
    }


def test_retry_yields_the_agent_until_the_ingestion_result_arrives(tmp_path: Path, monkeypatch) -> None:
    use_fresh_platform(monkeypatch, tmp_path)
    service = PipelineService(tmp_path / "history.sqlite3")
    source = service.run(SCENARIOS_DIR / "source_unavailable.json")
    worker_started = Event()
    release_worker = Event()
    original_run = service._run

    def wait_for_release(*args, run_id=None, **kwargs):
        if run_id is not None and run_id != source.run_id:
            worker_started.set()
            if not release_worker.wait(timeout=5):
                raise TimeoutError("Test did not release the retry worker.")
        return original_run(*args, run_id=run_id, **kwargs)

    monkeypatch.setattr(service, "_run", wait_for_release)
    outcome = service.analyze(source.run_id, scripted_model(action="retry_ingestion"))

    assert outcome.status == "waiting_for_action"
    assert worker_started.wait(timeout=2)
    workflow = service.incidents.get_for_run(source.run_id)
    assert workflow.status == "waiting_for_action"
    [initial_session] = service.incidents.list_sessions(source.run_id)
    assert initial_session.status == "waiting"
    assert initial_session.outcome["status"] == "waiting_for_action"
    [action] = service.actions.list_actions(workflow.incident_id)
    assert action.status == "running"
    assert service.is_action_in_flight(action.action_id)

    release_worker.set()
    service.wait_for_background_actions(workflow.incident_id, timeout=5)

    resumed = service.incidents.get_for_run(source.run_id)
    assert resumed.status == "resolved"
    assert len(service.incidents.list_attempts(workflow.incident_id)) == 2
    assert service.actions.get_action(action.action_id).status == "executed"
    sessions = [
        session for attempt in service.incidents.list_attempts(workflow.incident_id)
        for session in service.incidents.list_sessions(attempt.run_id)
    ]
    assert len(sessions) == 1
    assert sessions[0].session_id == initial_session.session_id
    assert sessions[0].outcome["status"] == "resolved"


def test_agent_evaluation_accepts_declining_retry_on_a_stale_source_snapshot(tmp_path: Path) -> None:
    report = evaluate_cases(
        with_agents=True,
        model=scripted_model(action="retry_ingestion"),
        scenario_ids=["orders-source-unavailable"],
        workdir=tmp_path,
    )

    assert report.passed_cases == 1
    assert report.failed_cases == 0
    assert report.results[0].model_calls
    assert report.results[0].duration_ms > 0
    assert Path(report.results[0].control_database).is_file()
    assert {
        check.name for check in report.results[0].checks if check.passed
    } >= {"cause_code", "required_evidence_tools", "uncertainty_codes", "action_requests"}


def test_agent_evaluation_uses_quarantine_preview_before_action(tmp_path: Path) -> None:
    report = evaluate_cases(
        with_agents=True,
        model=scripted_model(action="quarantine_failed_records"),
        scenario_ids=["orders-quality-issues"],
        workdir=tmp_path,
    )

    assert report.passed_cases == 1
    action_check = next(check for check in report.results[0].checks if check.name == "action_requests")
    assert action_check.passed
    assert action_check.expected == []
    assert action_check.actual == []


def test_team_records_each_request_once_across_action_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_fresh_platform(monkeypatch, tmp_path)
    base = scripted_model(action="retry_ingestion")
    requests = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert base.function is not None
        response = base.function(messages, info)
        assert isinstance(response, ModelResponse)
        response.usage = RequestUsage(input_tokens=100, output_tokens=20)
        response.model_name = "scripted-usage"
        requests.append(response)
        return response

    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(
        SCENARIOS_DIR / "source_unavailable.json", agent_model=FunctionModel(respond, model_name="scripted-usage"),
    )
    service.wait_for_background_actions(run.run_id)
    calls = TelemetryRepository(service.database).list_calls()

    assert len(calls) == len(requests)
    assert sum(call.input_tokens for call in calls) == len(requests) * 100
    assert sum(call.output_tokens for call in calls) == len(requests) * 20
    assert {call.model_name for call in calls} == {"scripted-usage"}
    assert {call.run_id for call in calls} == {run.run_id}
    [session] = service.incidents.list_sessions(run.run_id)
    assert {call.session_id for call in calls} == {session.session_id}


@pytest.mark.parametrize(
    ("scenario", "expected_output", "expected_records"),
    [
        ("duplicate_records.json", 40, [(40, ["unique-order"], "held")]),
        (
            "duplicate_and_invalid_records.json",
            39,
            [(12, ["valid-amount"], "held"), (40, ["unique-order"], "held")],
        ),
    ],
)
def test_quarantine_delivers_the_rest_and_records_never_reach_the_agents(
    tmp_path: Path,
    scenario: str,
    expected_output: int,
    expected_records: list[tuple[int, list[str], str]],
) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    seen: list[str] = []
    blocked = service.run(
        SCENARIOS_DIR / scenario,
        agent_model=scripted_model(action="quarantine_failed_records", seen=seen),
    )
    service.wait_for_background_actions(blocked.run_id)
    workflow = service.incidents.get_for_run(blocked.run_id)
    assert workflow.status == "resolved"
    delivered = service.runs.get_run(workflow.latest_run_id)
    assert len(delivered.output_records) == expected_output
    held = service.actions.list_failed_records(blocked.run_id)
    assert [(item.position, item.rule_ids, item.status) for item in held] == expected_records
    # Humans can review the held-back records; the agents only saw rules, counts and positions.
    assert seen and not any(re.search(r"ORD-\d", text) for text in seen)


def test_quarantine_yields_and_resumes_the_same_session(tmp_path: Path, monkeypatch) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    source = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    started, release = Event(), Event()
    original_run = service._run

    def wait_for_release(*args, run_id=None, **kwargs):
        if run_id is not None:
            started.set()
            if not release.wait(timeout=10):
                raise TimeoutError("Test did not release the quarantine worker.")
        return original_run(*args, run_id=run_id, **kwargs)

    monkeypatch.setattr(service, "_run", wait_for_release)
    try:
        outcome = service.analyze(source.run_id, scripted_model(action="quarantine_failed_records"))
        assert outcome.status == "waiting_for_action"
        assert started.wait(timeout=5)
        [session] = service.incidents.list_sessions(source.run_id)
        assert session.status == "waiting"
        assert service.incidents.get_for_run(source.run_id).status == "waiting_for_action"
        [action] = service.actions.list_actions(source.run_id)
        other = PipelineService(service.database.path)
        assert other.is_action_in_flight(action.action_id)
        with pytest.raises(PolicyDenied, match="still running"):
            other.recover_interrupted_actions(source.run_id)
    finally:
        release.set()
    other.wait_for_background_actions(source.run_id, timeout=30)
    [resumed] = service.incidents.list_sessions(source.run_id)
    assert resumed.session_id == session.session_id
    assert resumed.status == "completed"
    assert resumed.outcome["status"] == "resolved"
    assert len(service.actions.list_failed_records(source.run_id)) == 2


def test_retry_quality_failure_resumes_and_can_schedule_quarantine(tmp_path: Path, monkeypatch) -> None:
    use_fresh_platform(monkeypatch, tmp_path)
    service = PipelineService(tmp_path / "history.sqlite3")
    source = service.run(SCENARIOS_DIR / "source_unavailable.json")
    original_run = service._run
    contexts: list[str] = []
    original_team_run = AgentTeam.run
    retry_model = scripted_model(action="retry_ingestion")
    quarantine_model = scripted_model(action="quarantine_failed_records")

    def fail_retry_quality(scenario, *args, input_records=None, run_id=None, **kwargs):
        if run_id is not None and input_records is None:
            scenario = scenario.model_copy(update={"faults": [
                Fault(kind=FaultKind.SET_VALUE, row_index=0, field="amount", value=-1),
            ]})
        return original_run(scenario, *args, input_records=input_records, run_id=run_id, **kwargs)

    async def capture_context(self, incident_id, *, resume_context=""):
        contexts.append(resume_context)
        return await original_team_run(self, incident_id, resume_context=resume_context)

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = next(
            part.content for message in messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, UserPromptPart)
        )
        match = re.search(r"Current attempt(?: run_id)?: ([\w-]+)", prompt)
        assert match
        model = retry_model if match.group(1) == source.run_id else quarantine_model
        assert model.function is not None
        return model.function(messages, info)

    monkeypatch.setattr(service, "_run", fail_retry_quality)
    monkeypatch.setattr(AgentTeam, "run", capture_context)
    assert service.analyze(source.run_id, FunctionModel(respond)).status == "waiting_for_action"
    service.wait_for_background_actions(source.run_id, timeout=60)
    assert service.incidents.get_for_run(source.run_id).status == "resolved"
    actions = service.actions.list_actions(source.run_id)
    assert [action.action for action in actions] == ["retry_ingestion", "quarantine_failed_records"]
    [session] = service.incidents.list_sessions(source.run_id)
    assert all(action.session_id == session.session_id for action in actions)
    assert any("retry_ingestion" in context and "valid-amount" in context for context in contexts)


def test_repeated_failed_actions_stop_after_three_in_same_session(tmp_path: Path, monkeypatch) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    pipeline = service.current_pipeline("orders_daily")
    pipeline = pipeline.model_copy(update={
        "remediation": pipeline.remediation.model_copy(update={"max_quarantine_fraction": 0.2}),
    })
    monkeypatch.setattr(service, "current_pipeline", lambda _: pipeline)
    source = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    original_run = service._run

    def fail_again(*args, input_records=None, **kwargs):
        if input_records is not None:
            input_records = [dict(record) for record in input_records]
            input_records[0]["amount"] = -1
        return original_run(*args, input_records=input_records, **kwargs)

    monkeypatch.setattr(service, "_run", fail_again)
    outcome = service.analyze(source.run_id, scripted_model(action="quarantine_failed_records"))
    assert outcome.status == "waiting_for_action"
    service.wait_for_background_actions(source.run_id, timeout=60)
    workflow = service.incidents.get_for_run(source.run_id)
    assert workflow.status == "unresolved"
    [session] = service.incidents.list_sessions(source.run_id)
    assert session.status == "completed"
    assert "Limit of 3 automatic actions" in session.outcome["summary"]
    actions = service.actions.list_actions(source.run_id)
    assert len(actions) == 3
    assert all(action.session_id == session.session_id and action.status == "executed" for action in actions)
    calls = AuditRepository(service.database).list_calls(limit=None)
    assert any(call.tool == "quarantine_failed_records" and call.outcome == "blocked" for call in calls)


def test_quarantine_cannot_exceed_original_batch_limit_across_attempts(tmp_path: Path, monkeypatch) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    source = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    original_run = service._run

    def fail_again(*args, input_records=None, **kwargs):
        if input_records is not None:
            input_records = [dict(record) for record in input_records]
            input_records[0]["amount"] = -1
        return original_run(*args, input_records=input_records, **kwargs)

    monkeypatch.setattr(service, "_run", fail_again)
    service.analyze(source.run_id, scripted_model(action="quarantine_failed_records"))
    service.wait_for_background_actions(source.run_id, timeout=30)
    assert service.incidents.get_for_run(source.run_id).status == "awaiting_correction"
    assert len(service.actions.list_actions(source.run_id)) == 1
    assert len(service.actions.list_failed_records(source.run_id)) == 2
    assert any(
        "cumulative quarantine limit" in call.detail
        for call in AuditRepository(service.database).list_calls(limit=None)
        if call.tool == "quarantine_failed_records" and call.outcome == "blocked"
    )


@pytest.mark.parametrize("scenario,action", [
    ("source_unavailable.json", "retry_ingestion"),
    ("few_invalid_records.json", "quarantine_failed_records"),
])
def test_manual_action_recovery_resumes_same_session(tmp_path: Path, monkeypatch, scenario: str, action: str) -> None:
    use_fresh_platform(monkeypatch, tmp_path)
    service = PipelineService(tmp_path / "history.sqlite3")
    source = service.run(SCENARIOS_DIR / scenario)
    monkeypatch.setattr(service.action_service, "_dispatch_deferred_actions", lambda: None)
    outcome = service.analyze(source.run_id, scripted_model(action=action))
    assert outcome.status == "waiting_for_action"
    original_cause = outcome.probable_cause
    [original_session] = service.incidents.list_sessions(source.run_id)
    assert original_session.status == "waiting"
    [recovered] = service.recover_interrupted_actions(source.run_id)
    assert service.incidents.get_for_run(source.run_id).status == "analysis_failed"
    final = service.analyze(recovered["run_id"], scripted_model(action=action))
    assert final.status == "resolved"
    assert final.actions_taken == ["action:1"]
    assert final.probable_cause == original_cause
    assert action in final.summary
    [session] = service.incidents.list_sessions(source.run_id)
    assert session.session_id == original_session.session_id
    assert session.status == "completed"
    assert service.actions.list_actions(source.run_id)[0].session_id == session.session_id


def test_manual_recovery_preserves_session_if_process_stops_before_pause(tmp_path: Path, monkeypatch) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    source = service.run(SCENARIOS_DIR / "few_invalid_records.json")
    monkeypatch.setattr(service.action_service, "_dispatch_deferred_actions", lambda: None)
    service.analyze(source.run_id, scripted_model(action="quarantine_failed_records"))
    [session] = service.incidents.list_sessions(source.run_id)
    with service.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_sessions SET status = 'running', active_since = '2000-01-01T00:00:00+00:00' "
            "WHERE session_id = ?", (session.session_id,),
        )
        connection.execute(
            "UPDATE incident_workflows SET status = 'investigating' WHERE incident_id = ?", (source.run_id,),
        )
    [recovered] = service.recover_interrupted_actions(source.run_id)
    assert service.analyze(recovered["run_id"], scripted_model()).status == "resolved"
    [resumed] = service.incidents.list_sessions(source.run_id)
    assert resumed.session_id == session.session_id and resumed.status == "completed"


def test_quarantine_is_denied_when_too_many_records_fail(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    blocked = service.run(
        SCENARIOS_DIR / "quality_issues.json", agent_model=scripted_model(action="quarantine_failed_records"),
    )
    assert service.incidents.get_for_run(blocked.run_id).status == "awaiting_correction"
    assert service.actions.list_actions(blocked.run_id) == []
    [preview] = [
        call for call in AuditRepository(service.database).list_calls(run_id=blocked.run_id)
        if call.tool == "preview_quarantine"
    ]
    assert json.loads(preview.detail)["eligible"] is False
    assert not any(
        call.tool == "quarantine_failed_records"
        for call in AuditRepository(service.database).list_calls(run_id=blocked.run_id)
    )


def test_remediation_reuses_validated_source_status_without_guessing_or_requerying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_fresh_platform(monkeypatch, tmp_path)
    service = PipelineService(tmp_path / "history.sqlite3")
    prompts: list[str] = []
    failed = service.run(
        SCENARIOS_DIR / "source_unavailable.json",
        agent_model=scripted_model(action="retry_ingestion", prompts=prompts),
    )
    service.wait_for_background_actions(failed.run_id)
    [session] = service.incidents.list_sessions(failed.run_id)
    reports = [
        json.loads(step.message) for step in service.incidents.list_steps(session.session_id)
        if step.kind == "completed" and step.agent in {"investigation", "remediation"}
    ]
    assert [r["decision"] for r in reports] == ["complete", "action_scheduled"]
    assert service.incidents.get_for_run(failed.run_id).status == "resolved"
    handoff_prompts = [
        prompt for prompt in prompts
        if "Validated source evidence from successful current-attempt tools" in prompt
    ]
    assert handoff_prompts
    assert all('"source_system": "orders-export-api"' in prompt for prompt in handoff_prompts)
    assert all('"status": "degraded"' in prompt for prompt in handoff_prompts)
    assert all('"fresh": true' in prompt for prompt in handoff_prompts)
    source_status_calls = [
        call for call in AuditRepository(service.database).list_calls(run_id=failed.run_id)
        if call.tool == "get_source_status"
    ]
    assert len(source_status_calls) == 2
    assert all(call.outcome == "ok" for call in source_status_calls)
    assert all(call.arguments["system_id"] == "orders-export-api" for call in source_status_calls)
    assert {call.agent for call in source_status_calls} == {"investigation", "remediation"}


def test_team_stops_repeated_tasks_and_queries_without_new_evidence(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    failed = service.run(SCENARIOS_DIR / "source_unavailable.json")

    async def investigate() -> None:
        async with PlatformClient(build_server()) as platform:
            team = AgentTeam(scripted_model(follow_up=True), service.runs, platform, failed.run_id, lambda *_: None)
            with pytest.raises(ModelRetry, match="investigation first"):
                await team.ask("remediation", "Try recovery before investigation.")
            await team.ask("investigation", "Initial diagnosis.")
            with pytest.raises(ModelRetry, match="Do not repeat"):
                await team.ask("investigation", "Initial diagnosis.")
            await team.ask("remediation", "Choose next step.")
            with pytest.raises(ModelRetry, match="investigation first"):
                await team.ask("remediation", "Try without the missing evidence.")
            await team.ask("investigation", "Recheck the original evidence.")
            await team.ask("remediation", "Reconsider with no new facts.")
            assert team.no_progress == 2
            with pytest.raises(ModelRetry, match="No new evidence"):
                await team.ask("investigation", "Another differently worded repetition.")

    asyncio.run(investigate())


def test_failed_quarantine_attempt_is_investigated_before_more_remediation(tmp_path: Path, monkeypatch) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    pipeline = service.current_pipeline("orders_daily")
    pipeline = pipeline.model_copy(update={"rules": [
        rule.model_copy(update={"minimum_count": 39}) if rule.rule_id == "minimum-volume" else rule
        for rule in pipeline.rules
    ]})
    monkeypatch.setattr(service, "current_pipeline", lambda _: pipeline)
    base = scripted_model(action="quarantine_failed_records")
    prompts = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if "ask_investigation" in {tool.name for tool in info.function_tools}:
            prompts.extend(
                part.content for message in messages if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, UserPromptPart)
            )
        assert base.function is not None
        return base.function(messages, info)

    blocked = service.run(SCENARIOS_DIR / "few_invalid_records.json", agent_model=FunctionModel(respond))
    service.wait_for_background_actions(blocked.run_id)
    workflow = service.incidents.get_for_run(blocked.run_id)
    assert workflow.status == "awaiting_correction"
    latest = service.runs.get_run(workflow.latest_run_id)
    assert [finding.rule_id for finding in latest.findings] == ["minimum-volume"]
    assert latest.output_records == []
    assert len(service.actions.list_failed_records(workflow.incident_id)) == 2
    [session] = service.incidents.list_sessions(blocked.run_id)
    assert any("quarantine_failed_records" in prompt and "minimum-volume" in prompt for prompt in prompts)
    completed = [
        step.agent for step in service.incidents.list_steps(session.session_id)
        if step.kind == "completed"
    ]
    assert completed == [
        "investigation", "remediation", "orchestrator", "investigation", "remediation",
        "orchestrator", "verification",
    ]


def test_final_recovery_hook_reads_destination_after_orchestrator_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_fresh_platform(monkeypatch, tmp_path)
    service = PipelineService(tmp_path / "history.sqlite3")
    original = AgentTeam.run

    async def lose_delivery_after_response(self, incident_id, *, resume_context=""):
        outcome = await original(self, incident_id, resume_context=resume_context)
        if outcome.status == "waiting_for_action":
            return outcome
        service.simulator.destination.delete_run(self.run_id)
        return outcome.model_copy(update={"status": "resolved"})

    monkeypatch.setattr(AgentTeam, "run", lose_delivery_after_response)
    service.run(
        SCENARIOS_DIR / "source_unavailable.json",
        agent_model=scripted_model(action="retry_ingestion"),
    )
    [action] = service.actions.list_actions()
    with pytest.raises(AgentExecutionError, match="deterministic recovery verification failed"):
        service.wait_for_background_actions(action.incident_id)
    action = service.actions.get_action(action.action_id)
    workflow = service.incidents.get_for_run(action.source_run_id)
    assert workflow.status == "analysis_failed"
    assert workflow.latest_run_id == action.result_run_id
    assert service.runs.get_output(workflow.latest_run_id) == []


def test_stale_investigation_restarts_with_persisted_checkpoint_context(tmp_path: Path, monkeypatch) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    failed = service.run(SCENARIOS_DIR / "quality_issues.json")
    session_id = "abandoned-investigation"
    service.incidents.start_session(session_id, failed.run_id)
    service.incidents.append_step(
        session_id, "investigation", "completed",
        '{"role":"investigation","summary":"Persisted diagnosis checkpoint."}',
    )
    with service.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_sessions SET active_since = '2000-01-01T00:00:00+00:00' WHERE session_id = ?",
            (session_id,),
        )

    service.recover_stale_investigation(failed.run_id)

    contexts: list[str] = []
    original = AgentTeam.run

    async def capture_checkpoint(self, incident_id, *, resume_context=""):
        contexts.append(resume_context)
        return await original(self, incident_id, resume_context=resume_context)

    monkeypatch.setattr(AgentTeam, "run", capture_checkpoint)
    service.analyze(failed.run_id, scripted_model())

    sessions = service.incidents.list_sessions(failed.run_id)
    assert [session.status for session in sessions] == ["failed", "completed"]
    assert len(contexts) == 1
    assert "Persisted diagnosis checkpoint." in contexts[0]


def test_stale_investigation_keeps_its_selected_model_after_restart(tmp_path: Path, monkeypatch) -> None:
    from data_quality_agent.harness.team import AgentTeam

    path = tmp_path / "history.sqlite3"
    service = PipelineService(path)
    failed = service.run(SCENARIOS_DIR / "quality_issues.json")
    service.incidents.start_session("interrupted-model", failed.run_id, "openai:gpt-4.1")
    with service.database.transaction() as connection:
        connection.execute("UPDATE agent_sessions SET active_since = '2000-01-01T00:00:00+00:00'")
    service = PipelineService(path)
    service.recover_stale_investigation(failed.run_id)
    with pytest.raises(ValueError, match="original model"):
        service.analyze(failed.run_id, "openai:gpt-4.1-nano")

    original_init = AgentTeam.__init__
    observed = []

    def fake_init(self, model, *args, **kwargs):
        observed.append(model)
        original_init(self, scripted_model(), *args, **kwargs)

    monkeypatch.setattr(AgentTeam, "__init__", fake_init)
    service.analyze(failed.run_id, "openai:gpt-4.1")
    assert observed == ["openai:gpt-4.1"]
    assert [session.selected_model for session in service.incidents.list_sessions(failed.run_id)] == [
        "openai:gpt-4.1", "openai:gpt-4.1",
    ]


def test_action_resume_rejects_a_different_model(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    failed = service.run(SCENARIOS_DIR / "quality_issues.json")
    service.incidents.start_session("waiting-model", failed.run_id, "openai:gpt-4.1")
    action_id = service.actions.claim(
        failed.run_id, failed.run_id, "quarantine_failed_records", "remediation", session_id="waiting-model",
    )
    service.actions.complete(action_id, result_run_id=failed.run_id, detail="completed")
    with service.database.transaction() as connection:
        connection.execute("UPDATE agent_sessions SET status = 'waiting' WHERE session_id = 'waiting-model'")
        connection.execute("UPDATE incident_workflows SET status = 'waiting_for_action'")
    service = PipelineService(service.database.path)
    with pytest.raises(ValueError, match="original model"):
        service.analyze(failed.run_id, "openai:gpt-4.1-nano")
    assert service.incidents.session_model("waiting-model") == "openai:gpt-4.1"
