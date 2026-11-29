"""Agent investigation orchestration and checkpointing."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic_ai.models import Model

from data_quality_agent.constants import MAX_ACTIONS_PER_SESSION
from data_quality_agent.harness.orchestrator import OrchestrationResult
from data_quality_agent.harness.recovery import confirm_recovery
from data_quality_agent.harness.team import AgentExecutionError, AgentTeam
from data_quality_agent.simulator.engine import EventListener
from data_quality_agent.simulator.models import EventKind, LogLevel, PipelineEvent, StageName, StageStatus
from data_quality_agent.tools import PlatformClient

if TYPE_CHECKING:
    from data_quality_agent.service import PipelineService


class InvestigationService:
    """Run and resume investigations for a pipeline service."""

    def __init__(self, service: PipelineService) -> None:
        self.service = service

    def analyze(
        self, run_id: str, model: Model | str, *, on_event: EventListener | None = None,
        _resume_session_id: str | None = None,
    ) -> OrchestrationResult:
        incident = self.service.incidents.get_for_run(run_id)
        if incident is None or incident.latest_run_id != run_id:
            raise ValueError("The analysis must use the incident's latest attempt.")
        if incident.status == "resolved":
            raise ValueError("This incident has already been resolved.")
        result = self.service._stored_run(run_id)
        resume_context = self._investigation_checkpoint(incident.incident_id)
        waiting_session = self.service.incidents.waiting_session_for_result(incident.incident_id, run_id)
        if _resume_session_id is None and waiting_session is not None and any(
            self.service.action_service.is_action_in_flight(action.action_id)
            for action in self.service.actions.list_actions(incident.incident_id)
            if action.session_id == waiting_session
        ):
            raise ValueError("The action is still completing; wait before resuming the analysis.")
        if _resume_session_id is not None and _resume_session_id != waiting_session:
            raise ValueError("The completed action does not match the waiting session.")
        session_id = _resume_session_id or waiting_session
        prior_outcome = self.service.incidents.session_outcome(session_id) if session_id is not None else None
        if session_id is None:
            sessions = [
                session for attempt in self.service.incidents.list_attempts(incident.incident_id)
                for session in self.service.incidents.list_sessions(attempt.run_id)
            ]
            if sessions and sessions[-1].error == "Investigation interrupted; explicitly resumed by an operator.":
                selected = sessions[-1].selected_model
                if selected is not None and (not isinstance(model, str) or model != selected):
                    raise ValueError("Resuming requires the investigation's original model.")
            session_id = str(uuid4())
            self.service.incidents.start_session(session_id, run_id, model if isinstance(model, str) else None)
        else:
            selected = self.service.incidents.session_model(session_id)
            if selected is not None:
                if not isinstance(model, str) or selected != model:
                    raise ValueError("Resuming requires the investigation's original model.")
            elif isinstance(model, str):
                self.service.incidents.set_legacy_session_model(session_id, model)
            self.service.incidents.resume_session(session_id, incident.incident_id, run_id)
        session_actions = [
            action for action in self.service.actions.list_actions(incident.incident_id) if action.session_id == session_id
        ]
        executed_actions = [action for action in session_actions if action.status == "executed"]
        actions_used = len(session_actions)
        if session_actions:
            resume_context += "\nActions saved in this session:\n" + "\n".join(
                f"action:{action.action_id} {action.action}: {action.status}; "
                f"previous attempt={action.source_run_id}; new attempt={action.result_run_id}; "
                f"{action.detail}"
                for action in session_actions
            )
            resume_context += (
                f"\nAutomatic action limit for this session: {actions_used}/{MAX_ACTIONS_PER_SESSION}."
            )

        def emit(kind: EventKind, message: str, status: StageStatus | None = None) -> None:
            event = PipelineEvent(
                run_id=run_id, sequence=len(result.events), timestamp=datetime.now(timezone.utc),
                kind=kind, stage=StageName.AGENT_INTERVENTION, status=status, message=message,
                level=LogLevel.ERROR if status == StageStatus.FAILED else LogLevel.INFO,
            )
            result.events.append(event)
            self.service.runs.append_event(event)
            if on_event is not None:
                on_event(event)

        def step(agent: str, kind: str, message: str) -> None:
            self.service.incidents.append_step(session_id, agent, kind, message)
            emit(EventKind.LOG, f"{agent}: {kind}" + (f" — {message}" if kind in ("tool", "action", "blocked") else ""))

        async def investigate() -> tuple[OrchestrationResult, str]:
            async with PlatformClient() as platform:
                team = AgentTeam(
                    model, self.service.runs, platform, run_id, step, executor=self.service, session_id=session_id,
                    on_action_scheduled=lambda action: self.service.action_service._defer_scheduled_action(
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
                        "summary": f"{outcome.summary} Limit of {MAX_ACTIONS_PER_SESSION} automatic actions reached.",
                        "next_step": "Human review is required before starting another cycle.",
                    })
                try:
                    confirmed = confirm_recovery(
                        outcome,
                        self.service._stored_run(latest_run_id),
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
            self.service.incidents.append_step(session_id, "orchestrator", "error", detail)
            self.service.incidents.finish_session(session_id, error=detail)
            # An action may have created a newer attempt before the failure.
            latest = self.service.incidents.get_for_run(run_id)
            self.service.incidents.set_status(
                incident.incident_id, "analysis_failed", run_id=latest.latest_run_id if latest else run_id,
            )
            for stage in result.stages:
                if stage.name == StageName.AGENT_INTERVENTION:
                    stage.status = StageStatus.FAILED
            emit(EventKind.STAGE_FINISHED, f"Agent investigation failed: {detail}", StageStatus.FAILED)
            self.service.runs.finish_run(result)
            raise AgentExecutionError(run_id, f"Agent investigation failed: {detail}") from error
        status = (
            StageStatus.PENDING
            if outcome.status == "waiting_for_action"
            else StageStatus.SUCCEEDED
        )
        for stage in result.stages:
            if stage.name == StageName.AGENT_INTERVENTION:
                stage.status = status
        emit(EventKind.STAGE_FINISHED, f"Agent investigation: {outcome.status}.", status)
        if outcome.status == "waiting_for_action":
            self.service.incidents.pause_session(session_id, incident.incident_id, latest_run_id, outcome)
        else:
            self.service.incidents.finish_session(session_id, outcome=outcome)
            self.service.incidents.set_status(incident.incident_id, outcome.status, run_id=latest_run_id)
        self.service.runs.finish_run(result)
        if outcome.status == "waiting_for_action":
            self.service.action_service._dispatch_deferred_actions()
        return outcome

    def _investigation_checkpoint(self, incident_id: str, *, limit: int = 4000) -> str:
        attempts = self.service.incidents.list_attempts(incident_id)
        sessions = [
            session
            for attempt in attempts
            for session in self.service.incidents.list_sessions(attempt.run_id)
            if session.status != "running"
        ]
        lines: list[str] = []
        for session in sessions[-3:]:
            for step in self.service.incidents.list_steps(session.session_id):
                if step.kind in {"completed", "action", "error"}:
                    lines.append(f"{step.agent}/{step.kind}: {step.message}")
        return "\n".join(lines)[-limit:]
