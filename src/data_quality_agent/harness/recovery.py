"""Recovery is confirmed by deterministic state, not by an agent's conclusion."""

from __future__ import annotations

from collections.abc import Sequence

from data_quality_agent.harness.orchestrator import OrchestrationResult
from data_quality_agent.persistence.models import IncidentAction
from data_quality_agent.simulator.models import PipelineRun, PipelineStatus, QualityStatus


def recovery_verified(run: PipelineRun | None) -> bool:
    """The deterministic recovery criterion: all rules passed and the delivery was read back intact."""
    return bool(
        run is not None
        and run.pipeline_status == PipelineStatus.SUCCEEDED
        and run.quality_status == QualityStatus.PASS
        and not run.findings
        and run.output_records == run.records
    )


def confirm_recovery(
    outcome: OrchestrationResult,
    run: PipelineRun,
    *,
    executed_actions: Sequence[IncidentAction] = (),
    prior_outcome: OrchestrationResult | None = None,
) -> OrchestrationResult:
    """Final service hook, after orchestration and before persisting the incident outcome."""
    if not recovery_verified(run):
        if outcome.status == "resolved":
            raise ValueError(
                f"Orchestrator returned resolved for {run.run_id}, "
                "but deterministic recovery verification failed."
            )
        return outcome
    actions = [action for action in executed_actions if action.status == "executed"]
    summary = "Recovery confirmed by code: quality checks passed and delivery was verified."
    if actions:
        action_details = ", ".join(
            f"{action.action} ({action.detail})" if action.detail else action.action
            for action in actions
        )
        summary = (
            f"Recovery confirmed after executing {action_details}; quality checks passed and "
            f"{len(run.output_records)} records were delivered."
        )
    return outcome.model_copy(update={
        "status": "resolved",
        "summary": summary,
        "probable_cause": (
            prior_outcome.probable_cause if prior_outcome is not None else outcome.probable_cause
        ),
        "actions_taken": [f"action:{action.action_id}" for action in actions],
        "next_step": "No further correction is needed.",
    })
