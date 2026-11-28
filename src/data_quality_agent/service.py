"""Application service: run a pipeline, keep its history in the control database and deliver
approved data to the separate destination (warehouse) file."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import Any
from uuid import uuid4

from pydantic_ai.models import Model

from data_quality_agent.harness.orchestrator import OrchestrationResult
from data_quality_agent.harness.policies import PolicyDenied, check_retry, plan_quarantine
from data_quality_agent.harness.recovery import confirm_recovery
from data_quality_agent.harness.team import AgentExecutionError, AgentTeam
from data_quality_agent.corrections import parse_corrected_batch
from data_quality_agent.persistence.actions import MAX_ACTIONS_PER_SESSION, ActionRepository
from data_quality_agent.persistence.approvals import ApprovalRepository
from data_quality_agent.persistence.database import DEFAULT_DATABASE, Database
from data_quality_agent.persistence.incidents import IncidentRepository
from data_quality_agent.persistence.models import ActionName, IncidentState, IncidentWorkflow
from data_quality_agent.persistence.rule_changes import RuleChangeRepository
from data_quality_agent.persistence.repository import RunRepository
from data_quality_agent.simulator.engine import (
    SCENARIOS_DIR,
    EventListener,
    PipelineSimulator,
    load_pipeline,
    load_scenario,
)
from data_quality_agent.simulator.destination import SQLiteDestination
from data_quality_agent.simulator.models import (
    EventKind, FaultKind, LogLevel, PipelineDefinition, PipelineEvent, PipelineRun, PipelineStatus,
    Scenario, StageName, StageStatus,
)
from data_quality_agent.tools import PlatformClient

WAREHOUSE_FILENAME = "warehouse.sqlite3"
_ACTION_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="data-quality-action")
_BACKGROUND_FUTURES: dict[tuple[str, int], Future[None]] = {}
_BACKGROUND_FUTURES_LOCK = Lock()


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
        self._deferred_actions: dict[int, tuple[Model | str, str]] = {}
        # By default the warehouse sits next to the control database (runs/warehouse.sqlite3).
        if warehouse_path is None:
            warehouse_path = self.database.path.parent / WAREHOUSE_FILENAME
        self.simulator = PipelineSimulator(warehouse_path=warehouse_path)

    def clean(self) -> None:
        """Reset this workspace, including retained evaluations, but never its source data."""
        evaluation_root = self.database.path.resolve().parent / "evaluations"
        case_databases: list[tuple[Path, Path]] = []
        if evaluation_root.is_symlink():
            raise ValueError("A pasta de avaliações não pode ser uma ligação simbólica.")
        for evaluation in sorted(evaluation_root.glob("evaluation-*")):
            if evaluation.is_symlink():
                raise ValueError(f"A avaliação não pode ser uma ligação simbólica: {evaluation}")
            if not evaluation.is_dir():
                continue
            for case in sorted(evaluation.iterdir()):
                if case.is_symlink():
                    raise ValueError(f"O caso não pode ser uma ligação simbólica: {case}")
                if case.is_dir():
                    case_databases.append((case / "control.sqlite3", case / WAREHOUSE_FILENAME))
        paths = [
            self.database.path, self.simulator.destination.path,
            *(path for pair in case_databases for path in pair),
        ]
        for path in paths:
            if path.is_symlink():
                raise ValueError(f"A base a limpar não pode ser uma ligação simbólica: {path}")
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
            raise ValueError(f"A execução '{run_id}' não está concluída.")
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
            raise ValueError("Indica o motivo da correção.")
        records = parse_corrected_batch(payload)
        incident = self.incidents.get_for_run(run_id)
        if incident is None:
            raise ValueError("Esta execução não pertence a um incidente.")
        if run_id != incident.latest_run_id:
            raise ValueError("Submete a correção para a tentativa mais recente do incidente.")
        latest = self._stored_run(incident.latest_run_id)
        if latest.pipeline_status == PipelineStatus.SUCCEEDED:
            raise ValueError("O último lote já foi carregado. Verifica-o sem criar outra entrega.")
        original = self._stored_run(incident.incident_id)
        summary = self.runs.get_summary(original.run_id)
        if summary is None:
            raise ValueError("A execução original não foi encontrada.")
        pipeline = self.runs.get_pipeline(original.pipeline_id, summary.pipeline_version)
        if pipeline is None:
            raise ValueError("A definição original da pipeline não foi encontrada.")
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

    # Automatic actions (asked by the remediation agent, allowed by harness/policies.py) ----------

    def source_system(self, run_id: str) -> str | None:
        pipeline = self._stored_pipeline(run_id)
        return pipeline.source_system if pipeline else None

    def retry_ingestion(
        self, run_id: str, *, requested_by: str, source_status: str | None,
        source_status_as_of: str | None,
    ) -> dict[str, Any]:
        incident, run, pipeline, scenario, detail = self._retry_context(
            run_id, source_status, source_status_as_of,
        )
        return self._action_attempt(
            incident.incident_id, run, pipeline, scenario, "retry_ingestion", requested_by,
            detail=detail, request={
                "source_status": source_status, "source_status_as_of": source_status_as_of,
            },
        )

    def schedule_retry_ingestion(
        self, run_id: str, *, requested_by: str, source_status: str | None,
        source_status_as_of: str | None, session_id: str | None,
    ) -> dict[str, Any]:
        incident, run, _, _, detail = self._retry_context(run_id, source_status, source_status_as_of)
        action_id = self.actions.claim(
            incident.incident_id, run.run_id, "retry_ingestion", requested_by,
            request={"source_status": source_status, "source_status_as_of": source_status_as_of},
            detail="Retry agendado; à espera do resultado da ingestão.",
            session_id=session_id,
        )
        return {
            "ref": f"action:{action_id}",
            "action_id": action_id,
            "action": "retry_ingestion",
            "status": "scheduled",
            "previous_run_id": run.run_id,
            "new_run_id": self.actions.execution_run_id(action_id),
            "detail": detail,
        }

    def _retry_context(
        self, run_id: str, source_status: str | None, source_status_as_of: str | None,
    ) -> tuple[IncidentWorkflow, PipelineRun, PipelineDefinition, Scenario, str]:
        incident, run, pipeline = self._action_context(run_id)
        check_retry(
            incident_kind=run.incident.kind if run.incident else None, run=run, pipeline=pipeline,
            retries_done=self.actions.count_executed(incident.incident_id, "retry_ingestion"),
            source_status=source_status, source_status_as_of=source_status_as_of,
        )
        bundled = self._bundled_scenario(run.scenario_id)
        if bundled is None:
            raise PolicyDenied(f"The source of scenario '{run.scenario_id}' is not known; it cannot be read again.")
        scenario = bundled.model_copy(update={"faults": [
            fault for fault in bundled.faults
            if fault.kind not in (FaultKind.SOURCE_UNAVAILABLE, FaultKind.PIPELINE_FAILURE)
        ]})
        detail = (
            f"Ingestão repetida: a plataforma reporta a origem como '{source_status}' "
            f"(snapshot {source_status_as_of})."
        )
        return incident, run, pipeline, scenario, detail

    def _quarantine_context(
        self, run_id: str, *, allow_waiting: bool = False, session_id: str | None = None,
    ) -> tuple[IncidentWorkflow, PipelineRun, PipelineDefinition, Scenario, dict[int, list[str]]]:
        incident, run, pipeline = self._action_context(run_id, allow_waiting=allow_waiting)
        held = plan_quarantine(run=run, pipeline=pipeline)
        if session_id is not None:
            previous = [
                action for action in self.actions.list_actions(incident.incident_id)
                if action.session_id == session_id and action.action == "quarantine_failed_records"
            ]
            original = self._stored_run(previous[0].source_run_id) if previous else run
            action_ids = {action.action_id for action in previous}
            already_held = sum(
                record.action_id in action_ids for record in self.actions.list_failed_records(incident.incident_id)
            )
            total = len(original.input_records)
            if not total or (already_held + len(held)) / total > pipeline.remediation.max_quarantine_fraction:
                raise PolicyDenied("The cumulative quarantine limit for this investigation would be exceeded.")
        # Data faults are already in the ingested records; only the scenario's delay still applies.
        bundled = self._bundled_scenario(run.scenario_id)
        scenario = Scenario(
            scenario_id=run.scenario_id, pipeline_id=run.pipeline_id, seed=run.seed,
            description="Automatic quarantine of the records that failed row-level rules.",
            faults=[fault for fault in (bundled.faults if bundled else []) if fault.kind == FaultKind.DELAY],
        )
        return incident, run, pipeline, scenario, held

    def schedule_quarantine(
        self, run_id: str, *, requested_by: str, session_id: str | None,
    ) -> dict[str, Any]:
        incident, run, _, _, held = self._quarantine_context(run_id, session_id=session_id)
        action_id = self.actions.claim(
            incident.incident_id, run.run_id, "quarantine_failed_records", requested_by,
            detail="Quarentena agendada; à espera do resultado da validação.", session_id=session_id,
        )
        return {
            "ref": f"action:{action_id}", "action_id": action_id, "action": "quarantine_failed_records",
            "status": "scheduled", "previous_run_id": run.run_id,
            "new_run_id": self.actions.execution_run_id(action_id),
            "detail": f"{len(held)} de {len(run.input_records)} registos a reter em quarentena.",
        }

    def quarantine_failed_records(self, run_id: str, *, requested_by: str) -> dict[str, Any]:
        incident, run, pipeline, scenario, held = self._quarantine_context(run_id)
        remaining = [record for index, record in enumerate(run.input_records) if index not in held]
        return self._action_attempt(
            incident.incident_id, run, pipeline, scenario, "quarantine_failed_records", requested_by,
            input_records=remaining,
            quarantined={index: (rules, run.input_records[index]) for index, rules in held.items()},
            detail=f"{len(held)} de {len(run.input_records)} registos retidos em quarentena.",
        )

    def _stored_pipeline(self, run_id: str) -> PipelineDefinition | None:
        summary = self.runs.get_summary(run_id)
        return self.runs.get_pipeline(summary.pipeline_id, summary.pipeline_version) if summary else None

    def _action_context(
        self, run_id: str, *, allow_waiting: bool = False,
    ) -> tuple[IncidentWorkflow, PipelineRun, PipelineDefinition]:
        incident = self.incidents.get_for_run(run_id)
        if incident is None:
            raise PolicyDenied("This run does not belong to an incident.")
        if incident.latest_run_id != run_id:
            raise PolicyDenied(f"Act only on the latest attempt of the incident ({incident.latest_run_id}).")
        allowed_statuses = {"investigating"}
        if allow_waiting:
            allowed_statuses.add("waiting_for_action")
        if incident.status not in allowed_statuses:
            raise PolicyDenied("Automatic actions run only during an agent investigation.")
        run = self._stored_run(run_id)
        pipeline = self._stored_pipeline(run_id)
        if pipeline is None:
            raise PolicyDenied("The pipeline definition of this run was not found.")
        return incident, run, pipeline

    def _defer_scheduled_action(
        self, result: dict[str, Any], model: Model | str, session_id: str,
    ) -> None:
        action_id = result.get("action_id")
        if result.get("status") != "scheduled" or not isinstance(action_id, int):
            raise ValueError("The scheduled action result is invalid.")
        if action_id in self._deferred_actions:
            raise ValueError(f"Action {action_id} was scheduled more than once in this investigation.")
        self._deferred_actions[action_id] = (model, session_id)

    def _dispatch_deferred_actions(self) -> None:
        for action_id, (model, session_id) in list(self._deferred_actions.items()):
            key = (str(self.database.path.resolve()), action_id)
            ready = Event()
            with _BACKGROUND_FUTURES_LOCK:
                active = _BACKGROUND_FUTURES.get(key)
                if active is not None and not active.done():
                    raise PolicyDenied(f"Action {action_id} is already running in the background.")
                future = _ACTION_WORKERS.submit(
                    self._run_scheduled_action, action_id, model, session_id, ready,
                )
                _BACKGROUND_FUTURES[key] = future
                ready.set()
            del self._deferred_actions[action_id]

    def is_action_in_flight(self, action_id: int) -> bool:
        key = (str(self.database.path.resolve()), action_id)
        with _BACKGROUND_FUTURES_LOCK:
            future = _BACKGROUND_FUTURES.get(key)
            return future is not None and not future.done()

    def wait_for_background_actions(self, incident_id: str, *, timeout: float = 120.0) -> None:
        """Wait for scheduled work and its agent continuation; intended for deterministic evaluation."""
        deadline = monotonic() + timeout
        while True:
            actions = self.actions.list_actions(incident_id)
            with _BACKGROUND_FUTURES_LOCK:
                futures = [
                    _BACKGROUND_FUTURES[(str(self.database.path.resolve()), action.action_id)]
                    for action in actions
                    if (str(self.database.path.resolve()), action.action_id) in _BACKGROUND_FUTURES
                ]
            pending = [future for future in futures if not future.done()]
            if not pending:
                for future in futures:
                    future.result()
                return
            for future in pending:
                future.result(timeout=max(0.0, deadline - monotonic()))

    def _run_scheduled_action(
        self, action_id: int, model: Model | str, session_id: str, ready: Event,
    ) -> None:
        if not ready.wait(timeout=5):
            raise RuntimeError("The background action was not released to its worker.")
        action = self.actions.get_action(action_id)
        if action is None:
            raise ValueError(f"Scheduled action {action_id} was not found.")
        try:
            quarantined = None
            input_records = None
            if action.action == "quarantine_failed_records":
                incident, source, pipeline, scenario, held = self._quarantine_context(
                    action.source_run_id, allow_waiting=True, session_id=action.session_id,
                )
                input_records = [record for index, record in enumerate(source.input_records) if index not in held]
                quarantined = {index: (rules, source.input_records[index]) for index, rules in held.items()}
                detail = f"{len(held)} de {len(source.input_records)} registos retidos em quarentena."
            else:
                incident, source, pipeline = self._action_context(action.source_run_id, allow_waiting=True)
                source_status = action.request.get("source_status")
                source_status_as_of = action.request.get("source_status_as_of")
                check_retry(
                    incident_kind=source.incident.kind if source.incident else None,
                    run=source, pipeline=pipeline,
                    retries_done=self.actions.count_executed(incident.incident_id, "retry_ingestion"),
                    source_status=source_status if isinstance(source_status, str) else None,
                    source_status_as_of=(
                        source_status_as_of if isinstance(source_status_as_of, str) else None
                    ),
                )
                bundled = self._bundled_scenario(source.scenario_id)
                if bundled is None:
                    raise PolicyDenied(f"The source of scenario '{source.scenario_id}' is not known.")
                scenario = bundled.model_copy(update={"faults": [
                    fault for fault in bundled.faults
                    if fault.kind not in (FaultKind.SOURCE_UNAVAILABLE, FaultKind.PIPELINE_FAILURE)
                ]})
                detail = f"Ingestão repetida: a plataforma reporta a origem como '{source_status}'."
            result = self._execute_claimed_action(
                action_id, incident.incident_id, source, pipeline, scenario,
                action.action, action.requested_by, detail,
                input_records=input_records, quarantined=quarantined,
            )
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            self.actions.fail(action_id, detail)
            workflow = self.incidents.get_for_run(action.source_run_id)
            if workflow is not None and workflow.status == "waiting_for_action":
                self.incidents.append_step(session_id, "remediation", "error", detail)
                self.incidents.finish_session(session_id, error=detail)
                self.incidents.set_status(
                    workflow.incident_id, "analysis_failed", run_id=workflow.latest_run_id,
                )
            return
        self.incidents.append_step(session_id, "remediation", "action", json.dumps(result))
        self.analyze(result["new_run_id"], model, _resume_session_id=session_id)

    @staticmethod
    def _bundled_scenario(scenario_id: str) -> Scenario | None:
        for path in sorted(SCENARIOS_DIR.glob("*.json")):
            scenario = load_scenario(path)
            if scenario.scenario_id == scenario_id:
                return scenario
        return None

    def _action_attempt(
        self, incident_id: str, run: PipelineRun, pipeline: PipelineDefinition, scenario: Scenario,
        action: ActionName, requested_by: str, *, detail: str,
        input_records: list[dict[str, Any]] | None = None,
        quarantined: dict[int, tuple[list[str], dict[str, Any]]] | None = None,
        request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        action_id = self.actions.claim(
            incident_id, run.run_id, action, requested_by, request=request,
        )
        return self._execute_claimed_action(
            action_id, incident_id, run, pipeline, scenario, action, requested_by, detail,
            input_records=input_records, quarantined=quarantined,
        )

    def _execute_claimed_action(
        self, action_id: int, incident_id: str, run: PipelineRun,
        pipeline: PipelineDefinition, scenario: Scenario,
        action: ActionName, requested_by: str, detail: str, *,
        input_records: list[dict[str, Any]] | None = None,
        quarantined: dict[int, tuple[list[str], dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        result = self._run(
            scenario, pipeline, input_records=input_records, incident_id=incident_id,
            reason=f"Ação automática '{action}' pedida pelo agente {requested_by}.",
            destination_path=run.destination,
            run_id=self.actions.execution_run_id(action_id),
        )
        self.actions.complete(action_id, result_run_id=result.run_id, detail=detail, quarantined=quarantined)
        return {
            "ref": f"action:{action_id}",
            "action": action,
            "status": "executed",
            "previous_run_id": run.run_id,
            "new_run_id": result.run_id,
            "pipeline_status": result.pipeline_status.value,
            "quality_status": result.quality_status.value,
            "failed_rules": [finding.rule_id for finding in result.findings],
            "records_delivered": len(result.output_records),
            "records_quarantined": len(quarantined or {}),
            "detail": detail,
        }

    def recover_interrupted_actions(self, incident_id: str) -> list[dict[str, Any]]:
        """Resume claimed actions by replaying the same deterministic run id or finalizing its outcome."""
        self.incidents.recover_stale_sessions(
            incident_id, stale_before=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        if self.incidents.has_active_session(incident_id):
            raise PolicyDenied("An agent investigation is still active; wait before resuming the action.")
        recovered: list[dict[str, Any]] = []
        interrupted = self.actions.list_interrupted(incident_id)
        if any(self.is_action_in_flight(action.action_id) for action in interrupted):
            raise PolicyDenied("The automatic action is still running; wait for its result before resuming.")
        for action in interrupted:
            source = self._stored_run(action.source_run_id)
            pipeline = self._stored_pipeline(source.run_id)
            if pipeline is None:
                raise PolicyDenied("The pipeline definition of an interrupted action was not found.")
            execution_run_id = action.execution_run_id
            if execution_run_id is None:
                prior_attempt = self.incidents.find_action_attempt(
                    incident_id, action.action, action.requested_by,
                )
                execution_run_id = self.actions.ensure_execution_run_id(action.action_id, prior_attempt)
            summary = self.runs.get_summary(execution_run_id)
            outcome_persisted = summary is not None and summary.status in ("succeeded", "blocked")
            quarantined = None
            detail = "Ação retomada com a mesma chave idempotente."
            if action.action == "quarantine_failed_records":
                held = plan_quarantine(run=source, pipeline=pipeline)
                quarantined = {
                    index: (rules, source.input_records[index]) for index, rules in held.items()
                }
                remaining = [
                    record for index, record in enumerate(source.input_records) if index not in held
                ]
                bundled = self._bundled_scenario(source.scenario_id)
                scenario = Scenario(
                    scenario_id=source.scenario_id, pipeline_id=source.pipeline_id, seed=source.seed,
                    description="Resumed quarantine action.",
                    faults=[fault for fault in (bundled.faults if bundled else []) if fault.kind == FaultKind.DELAY],
                )
                input_records = remaining
                detail = f"{len(held)} de {len(source.input_records)} registos retidos em quarentena."
            else:
                if outcome_persisted:
                    scenario = None
                    input_records = None
                    detail = "Resultado já persistido; ação retomada sem repetir a entrega."
                else:
                    source_status = action.request.get("source_status")
                    source_status_as_of = action.request.get("source_status_as_of")
                    check_retry(
                        incident_kind=source.incident.kind if source.incident else None,
                        run=source, pipeline=pipeline,
                        retries_done=self.actions.count_executed(incident_id, "retry_ingestion"),
                        source_status=source_status if isinstance(source_status, str) else None,
                        source_status_as_of=(
                            source_status_as_of if isinstance(source_status_as_of, str) else None
                        ),
                    )
                    bundled = self._bundled_scenario(source.scenario_id)
                    if bundled is None:
                        raise PolicyDenied(f"The source of scenario '{source.scenario_id}' is not known.")
                    scenario = bundled.model_copy(update={"faults": [
                        fault for fault in bundled.faults
                        if fault.kind not in (FaultKind.SOURCE_UNAVAILABLE, FaultKind.PIPELINE_FAILURE)
                    ]})
                    input_records = None
                    detail = f"Retry retomado; a origem reporta '{source_status}'."

            if outcome_persisted:
                result = self._stored_run(execution_run_id)
            else:
                if scenario is None:
                    raise RuntimeError("The interrupted action could not be reconstructed.")
                result = self._run(
                    scenario, pipeline, input_records=input_records, incident_id=incident_id,
                    reason=f"Ação automática '{action.action}' retomada.",
                    destination_path=source.destination, run_id=execution_run_id,
                )
            self.actions.complete(
                action.action_id, result_run_id=result.run_id, detail=detail, quarantined=quarantined,
            )
            self._deferred_actions.pop(action.action_id, None)
            if action.session_id is not None:
                self.incidents.append_step(action.session_id, "remediation", "action", json.dumps({
                    "ref": f"action:{action.action_id}", "action": action.action, "status": "executed",
                    "new_run_id": result.run_id, "pipeline_status": result.pipeline_status.value,
                    "quality_status": result.quality_status.value,
                    "failed_rules": [finding.rule_id for finding in result.findings], "detail": detail,
                }))
            recovered.append({
                "action_id": action.action_id, "run_id": result.run_id,
                "pipeline_status": result.pipeline_status.value,
            })
        if recovered:
            workflow = self.incidents.get_for_run(recovered[-1]["run_id"])
            if workflow is not None and workflow.status in {"investigating", "waiting_for_action"}:
                self.incidents.set_status(
                    incident_id, "analysis_failed", run_id=workflow.latest_run_id,
                )
        return recovered

    def recover_stale_investigation(self, incident_id: str) -> None:
        """Recover an abandoned session or prepare a fresh one from its checkpoint."""
        recovered = self.incidents.recover_stale_sessions(
            incident_id, stale_before=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        if not recovered:
            raise PolicyDenied("No agent investigation is stale enough to resume; wait at least 10 minutes.")

    def analyze(
        self, run_id: str, model: Model | str, *, on_event: EventListener | None = None,
        _resume_session_id: str | None = None,
    ) -> OrchestrationResult:
        incident = self.incidents.get_for_run(run_id)
        if incident is None or incident.latest_run_id != run_id:
            raise ValueError("A análise deve usar a tentativa mais recente do incidente.")
        if incident.status == "resolved":
            raise ValueError("Este incidente já foi resolvido.")
        result = self._stored_run(run_id)
        resume_context = self._investigation_checkpoint(incident.incident_id)
        waiting_session = self.incidents.waiting_session_for_result(incident.incident_id, run_id)
        if _resume_session_id is None and waiting_session is not None and any(
            self.is_action_in_flight(action.action_id)
            for action in self.actions.list_actions(incident.incident_id)
            if action.session_id == waiting_session
        ):
            raise ValueError("A ação ainda está a concluir; aguarda antes de retomar a análise.")
        if _resume_session_id is not None and _resume_session_id != waiting_session:
            raise ValueError("A ação concluída não corresponde à sessão em espera.")
        session_id = _resume_session_id or waiting_session
        prior_outcome = self.incidents.session_outcome(session_id) if session_id is not None else None
        if session_id is None:
            sessions = [
                session for attempt in self.incidents.list_attempts(incident.incident_id)
                for session in self.incidents.list_sessions(attempt.run_id)
            ]
            if sessions and sessions[-1].error == "Investigation interrupted; explicitly resumed by an operator.":
                selected = sessions[-1].selected_model
                if selected is not None and (not isinstance(model, str) or model != selected):
                    raise ValueError("A retoma deve usar o modelo original da investigação.")
            session_id = str(uuid4())
            self.incidents.start_session(session_id, run_id, model if isinstance(model, str) else None)
        else:
            selected = self.incidents.session_model(session_id)
            if selected is not None:
                if not isinstance(model, str) or selected != model:
                    raise ValueError("A retoma deve usar o modelo original da investigação.")
            elif isinstance(model, str):
                self.incidents.set_legacy_session_model(session_id, model)
            self.incidents.resume_session(session_id, incident.incident_id, run_id)
        session_actions = [
            action for action in self.actions.list_actions(incident.incident_id) if action.session_id == session_id
        ]
        executed_actions = [action for action in session_actions if action.status == "executed"]
        actions_used = len(session_actions)
        if session_actions:
            resume_context += "\nAções guardadas nesta sessão:\n" + "\n".join(
                f"action:{action.action_id} {action.action}: {action.status}; "
                f"tentativa anterior={action.source_run_id}; nova tentativa={action.result_run_id}; "
                f"{action.detail}"
                for action in session_actions
            )
            resume_context += (
                f"\nLimite de ações automáticas nesta sessão: {actions_used}/{MAX_ACTIONS_PER_SESSION}."
            )

        def emit(kind: EventKind, message: str, status: StageStatus | None = None) -> None:
            event = PipelineEvent(
                run_id=run_id, sequence=len(result.events), timestamp=datetime.now(timezone.utc),
                kind=kind, stage=StageName.AGENT_INTERVENTION, status=status, message=message,
                level=LogLevel.ERROR if status == StageStatus.FAILED else LogLevel.INFO,
            )
            result.events.append(event)
            self.runs.append_event(event)
            if on_event is not None:
                on_event(event)

        def step(agent: str, kind: str, message: str) -> None:
            self.incidents.append_step(session_id, agent, kind, message)
            emit(EventKind.LOG, f"{agent}: {kind}" + (f" — {message}" if kind in ("tool", "action", "blocked") else ""))

        async def investigate() -> tuple[OrchestrationResult, str]:
            async with PlatformClient() as platform:
                team = AgentTeam(
                    model, self.runs, platform, run_id, step, executor=self, session_id=session_id,
                    on_action_scheduled=lambda action: self._defer_scheduled_action(
                        action, model, session_id,
                    ),
                )
                outcome = await team.run(incident.incident_id, resume_context=resume_context)
                return outcome, team.run_id

        emit(EventKind.STAGE_STARTED, "Started agent investigation.")
        try:
            outcome, latest_run_id = asyncio.run(investigate())
            if outcome.status != "waiting_for_action":
                if actions_used >= MAX_ACTIONS_PER_SESSION and outcome.status != "resolved":
                    outcome = outcome.model_copy(update={
                        "status": "unresolved",
                        "summary": f"{outcome.summary} Limite de {MAX_ACTIONS_PER_SESSION} ações automáticas atingido.",
                        "next_step": "Revisão humana necessária antes de iniciar outro ciclo.",
                    })
                try:
                    confirmed = confirm_recovery(
                        outcome,
                        self._stored_run(latest_run_id),
                        executed_actions=executed_actions,
                        prior_outcome=prior_outcome,
                    )
                except ValueError as error:
                    step("verification", "error", str(error))
                    raise
                step("verification", "completed", json.dumps({
                    "run_id": latest_run_id,
                    "proposed_status": outcome.status,
                    "confirmed_status": confirmed.status,
                    "recovery_verified": confirmed.status == "resolved",
                }))
                outcome = confirmed
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            self.incidents.append_step(session_id, "orchestrator", "error", detail)
            self.incidents.finish_session(session_id, error=detail)
            # An action may have created a newer attempt before the failure.
            latest = self.incidents.get_for_run(run_id)
            self.incidents.set_status(
                incident.incident_id, "analysis_failed", run_id=latest.latest_run_id if latest else run_id,
            )
            for stage in result.stages:
                if stage.name == StageName.AGENT_INTERVENTION:
                    stage.status = StageStatus.FAILED
            emit(EventKind.STAGE_FINISHED, f"Agent investigation failed: {detail}", StageStatus.FAILED)
            self.runs.finish_run(result)
            raise AgentExecutionError(run_id, f"A investigação dos agentes falhou: {detail}") from error
        status = (
            StageStatus.PENDING
            if outcome.status in {"awaiting_correction", "waiting_for_action"}
            else StageStatus.SUCCEEDED
        )
        for stage in result.stages:
            if stage.name == StageName.AGENT_INTERVENTION:
                stage.status = status
        emit(EventKind.STAGE_FINISHED, f"Agent investigation: {outcome.status}.", status)
        if outcome.status == "waiting_for_action":
            self.incidents.pause_session(session_id, incident.incident_id, latest_run_id, outcome)
        else:
            self.incidents.finish_session(session_id, outcome=outcome)
            self.incidents.set_status(incident.incident_id, outcome.status, run_id=latest_run_id)
        self.runs.finish_run(result)
        if outcome.status == "waiting_for_action":
            self._dispatch_deferred_actions()
        return outcome

    def _investigation_checkpoint(self, incident_id: str, *, limit: int = 4000) -> str:
        attempts = self.incidents.list_attempts(incident_id)
        sessions = [
            session
            for attempt in attempts
            for session in self.incidents.list_sessions(attempt.run_id)
            if session.status != "running"
        ]
        lines: list[str] = []
        for session in sessions[-3:]:
            for step in self.incidents.list_steps(session.session_id):
                if step.kind in {"completed", "action", "error"}:
                    lines.append(f"{step.agent}/{step.kind}: {step.message}")
        return "\n".join(lines)[-limit:]
