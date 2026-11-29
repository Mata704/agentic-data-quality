"""Automatic remediation actions and durable recovery."""

from __future__ import annotations

import json
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event, Lock
from time import monotonic
from typing import TYPE_CHECKING, Any

from pydantic_ai.models import Model

from data_quality_agent.constants import ACTION_WORKER_COUNT, STALE_SESSION_AGE
from data_quality_agent.harness.policies import PolicyDenied, check_retry, plan_quarantine
from data_quality_agent.persistence.models import ActionName, IncidentWorkflow
from data_quality_agent.simulator.engine import SCENARIOS_DIR, load_scenario
from data_quality_agent.simulator.models import FaultKind, PipelineDefinition, PipelineRun, Scenario

if TYPE_CHECKING:
    from data_quality_agent.service import PipelineService

_ACTION_WORKERS = ThreadPoolExecutor(max_workers=ACTION_WORKER_COUNT, thread_name_prefix="data-quality-action")
_BACKGROUND_FUTURES: dict[tuple[str, int], Future[None]] = {}
_BACKGROUND_FUTURES_LOCK = Lock()


class ActionService:
    """Schedule, execute and recover automatic remediation actions."""

    def __init__(self, service: PipelineService) -> None:
        self.service = service
        self._deferred_actions: dict[int, tuple[Model | str, str]] = {}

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
        action_id = self.service.actions.claim(
            incident.incident_id, run.run_id, "retry_ingestion", requested_by,
            request={"source_status": source_status, "source_status_as_of": source_status_as_of},
            detail="Retry scheduled; waiting for the ingestion result.",
            session_id=session_id,
        )
        return {
            "ref": f"action:{action_id}",
            "action_id": action_id,
            "action": "retry_ingestion",
            "status": "scheduled",
            "previous_run_id": run.run_id,
            "new_run_id": self.service.actions.execution_run_id(action_id),
            "detail": detail,
        }

    def _retry_context(
        self, run_id: str, source_status: str | None, source_status_as_of: str | None,
    ) -> tuple[IncidentWorkflow, PipelineRun, PipelineDefinition, Scenario, str]:
        incident, run, pipeline = self._action_context(run_id)
        check_retry(
            incident_kind=run.incident.kind if run.incident else None, run=run, pipeline=pipeline,
            retries_done=self.service.actions.count_executed(incident.incident_id, "retry_ingestion"),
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
            f"Ingestion retried: the platform reports the source as '{source_status}' "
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
                action for action in self.service.actions.list_actions(incident.incident_id)
                if action.session_id == session_id and action.action == "quarantine_failed_records"
            ]
            original = self.service._stored_run(previous[0].source_run_id) if previous else run
            action_ids = {action.action_id for action in previous}
            already_held = sum(
                record.action_id in action_ids for record in self.service.actions.list_failed_records(incident.incident_id)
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
        action_id = self.service.actions.claim(
            incident.incident_id, run.run_id, "quarantine_failed_records", requested_by,
            detail="Quarantine scheduled; waiting for the validation result.", session_id=session_id,
        )
        return {
            "ref": f"action:{action_id}", "action_id": action_id, "action": "quarantine_failed_records",
            "status": "scheduled", "previous_run_id": run.run_id,
            "new_run_id": self.service.actions.execution_run_id(action_id),
            "detail": f"{len(held)} of {len(run.input_records)} records scheduled for quarantine.",
        }

    def quarantine_failed_records(self, run_id: str, *, requested_by: str) -> dict[str, Any]:
        incident, run, pipeline, scenario, held = self._quarantine_context(run_id)
        remaining = [record for index, record in enumerate(run.input_records) if index not in held]
        return self._action_attempt(
            incident.incident_id, run, pipeline, scenario, "quarantine_failed_records", requested_by,
            input_records=remaining,
            quarantined={index: (rules, run.input_records[index]) for index, rules in held.items()},
            detail=f"{len(held)} of {len(run.input_records)} records held in quarantine.",
        )

    def _stored_pipeline(self, run_id: str) -> PipelineDefinition | None:
        summary = self.service.runs.get_summary(run_id)
        return self.service.runs.get_pipeline(summary.pipeline_id, summary.pipeline_version) if summary else None

    def _action_context(
        self, run_id: str, *, allow_waiting: bool = False,
    ) -> tuple[IncidentWorkflow, PipelineRun, PipelineDefinition]:
        incident = self.service.incidents.get_for_run(run_id)
        if incident is None:
            raise PolicyDenied("This run does not belong to an incident.")
        if incident.latest_run_id != run_id:
            raise PolicyDenied(f"Act only on the latest attempt of the incident ({incident.latest_run_id}).")
        allowed_statuses = {"investigating"}
        if allow_waiting:
            allowed_statuses.add("waiting_for_action")
        if incident.status not in allowed_statuses:
            raise PolicyDenied("Automatic actions run only during an agent investigation.")
        run = self.service._stored_run(run_id)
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
            key = (str(self.service.database.path.resolve()), action_id)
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
        key = (str(self.service.database.path.resolve()), action_id)
        with _BACKGROUND_FUTURES_LOCK:
            future = _BACKGROUND_FUTURES.get(key)
            return future is not None and not future.done()

    def wait_for_background_actions(self, incident_id: str, *, timeout: float = 120.0) -> None:
        """Wait for scheduled work and its agent continuation; intended for deterministic evaluation."""
        deadline = monotonic() + timeout
        while True:
            actions = self.service.actions.list_actions(incident_id)
            with _BACKGROUND_FUTURES_LOCK:
                futures = [
                    _BACKGROUND_FUTURES[(str(self.service.database.path.resolve()), action.action_id)]
                    for action in actions
                    if (str(self.service.database.path.resolve()), action.action_id) in _BACKGROUND_FUTURES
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
        action = self.service.actions.get_action(action_id)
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
                detail = f"{len(held)} of {len(source.input_records)} records held in quarantine."
            else:
                incident, source, pipeline = self._action_context(action.source_run_id, allow_waiting=True)
                source_status = action.request.get("source_status")
                source_status_as_of = action.request.get("source_status_as_of")
                check_retry(
                    incident_kind=source.incident.kind if source.incident else None,
                    run=source, pipeline=pipeline,
                    retries_done=self.service.actions.count_executed(incident.incident_id, "retry_ingestion"),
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
                detail = f"Ingestion retried: the platform reports the source as '{source_status}'."
            result = self._execute_claimed_action(
                action_id, incident.incident_id, source, pipeline, scenario,
                action.action, action.requested_by, detail,
                input_records=input_records, quarantined=quarantined,
            )
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            self.service.actions.fail(action_id, detail)
            workflow = self.service.incidents.get_for_run(action.source_run_id)
            if workflow is not None and workflow.status == "waiting_for_action":
                self.service.incidents.append_step(session_id, "remediation", "error", detail)
                self.service.incidents.finish_session(session_id, error=detail)
                self.service.incidents.set_status(
                    workflow.incident_id, "analysis_failed", run_id=workflow.latest_run_id,
                )
            return
        self.service.incidents.append_step(session_id, "remediation", "action", json.dumps(result))
        self.service.analyze(result["new_run_id"], model, _resume_session_id=session_id)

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
        action_id = self.service.actions.claim(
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
        result = self.service._run(
            scenario, pipeline, input_records=input_records, incident_id=incident_id,
            reason=f"Automatic action '{action}' requested by agent {requested_by}.",
            destination_path=run.destination,
            run_id=self.service.actions.execution_run_id(action_id),
        )
        self.service.actions.complete(action_id, result_run_id=result.run_id, detail=detail, quarantined=quarantined)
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
        self.service.incidents.recover_stale_sessions(
            incident_id, stale_before=datetime.now(timezone.utc) - STALE_SESSION_AGE,
        )
        if self.service.incidents.has_active_session(incident_id):
            raise PolicyDenied("An agent investigation is still active; wait before resuming the action.")
        recovered: list[dict[str, Any]] = []
        interrupted = self.service.actions.list_interrupted(incident_id)
        if any(self.is_action_in_flight(action.action_id) for action in interrupted):
            raise PolicyDenied("The automatic action is still running; wait for its result before resuming.")
        for action in interrupted:
            source = self.service._stored_run(action.source_run_id)
            pipeline = self._stored_pipeline(source.run_id)
            if pipeline is None:
                raise PolicyDenied("The pipeline definition of an interrupted action was not found.")
            execution_run_id = action.execution_run_id
            if execution_run_id is None:
                prior_attempt = self.service.incidents.find_action_attempt(
                    incident_id, action.action, action.requested_by,
                )
                execution_run_id = self.service.actions.ensure_execution_run_id(action.action_id, prior_attempt)
            summary = self.service.runs.get_summary(execution_run_id)
            outcome_persisted = summary is not None and summary.status in ("succeeded", "blocked")
            quarantined = None
            detail = "Action resumed with the same idempotency key."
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
                detail = f"{len(held)} of {len(source.input_records)} records held in quarantine."
            else:
                if outcome_persisted:
                    scenario = None
                    input_records = None
                    detail = "Result already persisted; action resumed without repeating delivery."
                else:
                    source_status = action.request.get("source_status")
                    source_status_as_of = action.request.get("source_status_as_of")
                    check_retry(
                        incident_kind=source.incident.kind if source.incident else None,
                        run=source, pipeline=pipeline,
                        retries_done=self.service.actions.count_executed(incident_id, "retry_ingestion"),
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
                    detail = f"Retry resumed; the source reports '{source_status}'."

            if outcome_persisted:
                result = self.service._stored_run(execution_run_id)
            else:
                if scenario is None:
                    raise RuntimeError("The interrupted action could not be reconstructed.")
                result = self.service._run(
                    scenario, pipeline, input_records=input_records, incident_id=incident_id,
                    reason=f"Automatic action '{action.action}' resumed.",
                    destination_path=source.destination, run_id=execution_run_id,
                )
            self.service.actions.complete(
                action.action_id, result_run_id=result.run_id, detail=detail, quarantined=quarantined,
            )
            self._deferred_actions.pop(action.action_id, None)
            if action.session_id is not None:
                self.service.incidents.append_step(action.session_id, "remediation", "action", json.dumps({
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
            workflow = self.service.incidents.get_for_run(recovered[-1]["run_id"])
            if workflow is not None and workflow.status in {"investigating", "waiting_for_action"}:
                self.service.incidents.set_status(
                    incident_id, "analysis_failed", run_id=workflow.latest_run_id,
                )
        return recovered

    def recover_stale_investigation(self, incident_id: str) -> None:
        """Recover an abandoned session or prepare a fresh one from its checkpoint."""
        recovered = self.service.incidents.recover_stale_sessions(
            incident_id, stale_before=datetime.now(timezone.utc) - STALE_SESSION_AGE,
        )
        if not recovered:
            raise PolicyDenied("No agent investigation is stale enough to resume; wait at least 10 minutes.")
