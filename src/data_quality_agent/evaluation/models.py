"""Versioned evaluation expectations and machine-readable reports."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from data_quality_agent.harness.specialists import CauseCode, UncertaintyCode
from data_quality_agent.persistence.models import ActionName, IncidentState, ModelCall
from data_quality_agent.simulator.models import PipelineStatus, QualityStatus, Scenario


class AgentExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cause_code: CauseCode
    required_evidence_tools: list[str] = Field(default_factory=list)
    uncertainty_codes: list[UncertaintyCode] = Field(default_factory=list)
    incident_status: IncidentState
    expected_action: ActionName | None
    expected_action_requests: list[ActionName] = Field(default_factory=list)
    output_count: int
    required_roles: list[str] = Field(default_factory=list)


class EvaluationCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: str
    scenario_file: str
    split: Literal["development", "held_out"] = "development"
    pipeline_status: PipelineStatus
    quality_status: QualityStatus
    output_count: int
    required_findings: list[str] = Field(default_factory=list)
    agent: AgentExpectation | None = None


class EvaluationCheck(BaseModel):
    name: str
    passed: bool
    expected: Any
    actual: Any


class EvaluationAgentDiagnostic(BaseModel):
    attempt_run_id: str
    timestamp: datetime
    agent: str
    kind: Literal["validation_retry", "model_error"]
    message: str


class EvaluationCaseResult(BaseModel):
    scenario_id: str
    passed: bool
    run_id: str | None
    checks: list[EvaluationCheck]
    evaluation_case: EvaluationCase | None = None
    scenario: Scenario | None = None
    agent_diagnostics: list[EvaluationAgentDiagnostic] = Field(default_factory=list)
    error_type: str | None = None
    error_message: str | None = None
    duration_ms: float | None = None
    model_calls: list[ModelCall] = Field(default_factory=list)
    control_database: str | None = None


class EvaluationReport(BaseModel):
    schema_version: Literal[1, 2, 3, 4] = 4
    mode: Literal["deterministic", "agents"]
    split: Literal["all", "development", "held_out"] = "all"
    model_name: str | None = None
    started_at: datetime
    finished_at: datetime
    passed_cases: int
    failed_cases: int
    results: list[EvaluationCaseResult]


class EvaluationComparison(BaseModel):
    comparison_version: Literal[1] = 1
    requested_models: list[str]
    started_at: datetime
    finished_at: datetime
    reports: list[EvaluationReport]
    error: str | None = None
