"""Application service: run a pipeline, keep its history in the control database and deliver
approved data to the separate destination (warehouse) file."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic_ai.models import Model

from data_quality_agent.constants import (
    CONTROL_DATABASE_FILENAME,
    DEFAULT_DATABASE,
    EVALUATIONS_DIRECTORY,
    MAX_ACTIONS_PER_SESSION as MAX_ACTIONS_PER_SESSION,
    WAREHOUSE_FILENAME,
)
from data_quality_agent.harness.orchestrator import OrchestrationResult
from data_quality_agent.corrections import parse_corrected_batch
from data_quality_agent.persistence.actions import ActionRepository
from data_quality_agent.persistence.approvals import ApprovalRepository
from data_quality_agent.persistence.database import Database
from data_quality_agent.persistence.incidents import IncidentRepository
from data_quality_agent.persistence.models import IncidentState
from data_quality_agent.persistence.rule_changes import RuleChangeRepository
from data_quality_agent.persistence.repository import RunRepository
from data_quality_agent.services.actions import ActionService
from data_quality_agent.services.investigation import InvestigationService
from data_quality_agent.simulator.engine import (
    EventListener,
    PipelineSimulator,
    load_pipeline,
    load_scenario,
)
from data_quality_agent.simulator.destination import SQLiteDestination
from data_quality_agent.simulator.models import (
    PipelineDefinition, PipelineEvent, PipelineRun, PipelineStatus, Scenario,
)


class PipelineService:
    """Used by the CLI and the UI, so every run is persisted the same way."""

    def __init__(
        self, database_path: str | Path = DEFAULT_DATABASE, warehouse_path: str | Path | None = None,
    ) -> None:
        self.database = Database(database_path)
        self.runs = RunRepository(self.database)
        self.incidents = IncidentRepository(self.database)
        self.actions = ActionRepository(self.database)
        self.approvals = ApprovalRepository(self.database)
        self.rule_changes = RuleChangeRepository(self.database)
        self.action_service = ActionService(self)
        self.investigation_service = InvestigationService(self)
        # By default the warehouse sits next to the control database (runs/warehouse.sqlite3).
        if warehouse_path is None:
            warehouse_path = self.database.path.parent / WAREHOUSE_FILENAME
        self.simulator = PipelineSimulator(warehouse_path=warehouse_path)

    def clean(self) -> None:
        """Reset this workspace, including retained evaluations, but never its source data."""
        evaluation_root = self.database.path.resolve().parent / EVALUATIONS_DIRECTORY
        case_databases: list[tuple[Path, Path]] = []
        if evaluation_root.is_symlink():
            raise ValueError("The evaluations directory must not be a symbolic link.")
        for evaluation in sorted(evaluation_root.glob("evaluation-*")):
            if evaluation.is_symlink():
                raise ValueError(f"The evaluation must not be a symbolic link: {evaluation}")
            if not evaluation.is_dir():
                continue
            for case in sorted(evaluation.iterdir()):
                if case.is_symlink():
                    raise ValueError(f"The case must not be a symbolic link: {case}")
                if case.is_dir():
                    case_databases.append((case / CONTROL_DATABASE_FILENAME, case / WAREHOUSE_FILENAME))
        paths = [
            self.database.path, self.simulator.destination.path,
            *(path for pair in case_databases for path in pair),
        ]
        for path in paths:
            if path.is_symlink():
                raise ValueError(f"The database to clean must not be a symbolic link: {path}")
        # Keep the main history until all destinations and case databases have been cleared.
        for control, warehouse in case_databases:
            SQLiteDestination(warehouse).clear()
            if control.is_file():
                Database(control).clear()
        self.simulator.destination.clear()
        self.database.clear()

    def run(
        self,
        scenario: Scenario | str | Path,
        *,
        input_path: str | Path | None = None,
        input_records: list[dict[str, Any]] | None = None,
        on_event: EventListener | None = None,
        agent_model: Model | str | None = None,
    ) -> PipelineRun:
        if isinstance(scenario, (str, Path)):
            scenario = load_scenario(scenario)
        pipeline = self.current_pipeline(scenario.pipeline_id)
        result = self._run(
            scenario, pipeline, input_path=input_path, input_records=input_records, on_event=on_event,
        )
        if result.incident is not None:
            self.incidents.register(result.run_id)
            if agent_model is not None:
                self.analyze(result.run_id, agent_model, on_event=on_event)
                return self._stored_run(result.run_id)
        return result

    def current_pipeline(self, pipeline_id: str) -> PipelineDefinition:
        """Bundled definition plus currently approved, bounded rule overrides."""
        return self.rule_changes.apply_overrides(load_pipeline(pipeline_id))

    def _stored_run(self, run_id: str) -> PipelineRun:
        result = self.runs.get_run(run_id)
        if result is None:
            raise ValueError(f"Run '{run_id}' is not complete.")
        return result

    def _run(
        self, scenario: Scenario, pipeline: PipelineDefinition, *,
        input_path: str | Path | None = None,
        input_records: list[dict[str, Any]] | None = None,
        on_event: EventListener | None = None,
        incident_id: str | None = None, reason: str = "",
        destination_path: str | Path | None = None,
        run_id: str | None = None,
    ) -> PipelineRun:
        simulator = self.simulator if destination_path is None else PipelineSimulator(destination_path)
        if run_id is not None and self.runs.reset_interrupted_run(run_id):
            simulator.destination.delete_run(run_id)
        version = self.runs.register_pipeline(pipeline)
        started: list[str] = []

        def persist(event: PipelineEvent) -> None:
            # Events are written as they happen, so other processes can follow a run in progress.
            if not started:
                self.runs.start_run(
                    run_id=event.run_id,
                    pipeline_id=pipeline.pipeline_id,
                    pipeline_version=version,
                    scenario_id=scenario.scenario_id,
                    seed=scenario.seed,
                    destination=str(simulator.destination.path.resolve()),
                    started_at=event.timestamp,
                )
                if incident_id is not None:
                    self.incidents.add_attempt(incident_id, event.run_id, reason)
                started.append(event.run_id)
            self.runs.append_event(event)
            if on_event is not None:
                on_event(event)

        try:
            result = simulator.run(
                scenario, run_id=run_id, input_path=input_path, input_records=input_records,
                pipeline_definition=pipeline, on_event=persist,
            )
        except (OSError, ValueError) as error:
            if started:
                self.runs.fail_run(started[0], str(error))
            raise
        self.runs.finish_run(result)
        return result

    def correct(
        self, run_id: str, payload: str, reason: str, *,
        agent_model: Model | str | None = None, on_event: EventListener | None = None,
    ) -> PipelineRun:
        if not reason.strip():
            raise ValueError("Enter the reason for the correction.")
        records = parse_corrected_batch(payload)
        incident = self.incidents.get_for_run(run_id)
        if incident is None:
            raise ValueError("This run does not belong to an incident.")
        if run_id != incident.latest_run_id:
            raise ValueError("Submit the correction for the incident's latest attempt.")
        latest = self._stored_run(incident.latest_run_id)
        if latest.pipeline_status == PipelineStatus.SUCCEEDED:
            raise ValueError("The latest batch has already been loaded. Verify it without creating another delivery.")
        original = self._stored_run(incident.incident_id)
        summary = self.runs.get_summary(original.run_id)
        if summary is None:
            raise ValueError("The original run was not found.")
        pipeline = self.runs.get_pipeline(original.pipeline_id, summary.pipeline_version)
        if pipeline is None:
            raise ValueError("The original pipeline definition was not found.")
        scenario = Scenario(
            scenario_id=original.scenario_id, pipeline_id=original.pipeline_id, seed=original.seed,
            description="User-submitted correction of an existing incident.", faults=[],
        )
        self.incidents.claim_correction(incident)
        try:
            result = self._run(
                scenario, pipeline, input_records=records, on_event=on_event,
                incident_id=incident.incident_id, reason=reason.strip(), destination_path=original.destination,
            )
            status: IncidentState = (
                "resolved"
                if result.pipeline_status == PipelineStatus.SUCCEEDED and agent_model is None
                else "awaiting_correction"
            )
            self.incidents.set_status(incident.incident_id, status, run_id=result.run_id)
            if agent_model is not None:
                self.analyze(result.run_id, agent_model, on_event=on_event)
                return self._stored_run(result.run_id)
            return result
        except Exception:
            self.incidents.release_correction(incident.incident_id)
            raise

    def analyze(
        self, run_id: str, model: Model | str, *, on_event: EventListener | None = None,
        _resume_session_id: str | None = None,
    ) -> OrchestrationResult:
        return self.investigation_service.analyze(
            run_id, model, on_event=on_event, _resume_session_id=_resume_session_id,
        )

    def source_system(self, run_id: str) -> str | None:
        return self.action_service.source_system(run_id)

    def retry_ingestion(
        self, run_id: str, *, requested_by: str, source_status: str | None,
        source_status_as_of: str | None,
    ) -> dict[str, Any]:
        return self.action_service.retry_ingestion(
            run_id, requested_by=requested_by, source_status=source_status,
            source_status_as_of=source_status_as_of,
        )

    def schedule_retry_ingestion(
        self, run_id: str, *, requested_by: str, source_status: str | None,
        source_status_as_of: str | None, session_id: str | None,
    ) -> dict[str, Any]:
        return self.action_service.schedule_retry_ingestion(
            run_id, requested_by=requested_by, source_status=source_status,
            source_status_as_of=source_status_as_of, session_id=session_id,
        )

    def quarantine_failed_records(self, run_id: str, *, requested_by: str) -> dict[str, Any]:
        return self.action_service.quarantine_failed_records(run_id, requested_by=requested_by)

    def schedule_quarantine(
        self, run_id: str, *, requested_by: str, session_id: str | None,
    ) -> dict[str, Any]:
        return self.action_service.schedule_quarantine(
            run_id, requested_by=requested_by, session_id=session_id,
        )

    def is_action_in_flight(self, action_id: int) -> bool:
        return self.action_service.is_action_in_flight(action_id)

    def wait_for_background_actions(self, incident_id: str, *, timeout: float = 120.0) -> None:
        self.action_service.wait_for_background_actions(incident_id, timeout=timeout)

    def recover_interrupted_actions(self, incident_id: str) -> list[dict[str, Any]]:
        return self.action_service.recover_interrupted_actions(incident_id)

    def recover_stale_investigation(self, incident_id: str) -> None:
        self.action_service.recover_stale_investigation(incident_id)
