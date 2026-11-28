"""When an automatic action may run. Decided in code from stored facts, never by the model.

Each pipeline opts in through `remediation` in its definition file (max retries, quarantine limit).
Whatever an action does, the new attempt goes through every quality rule again before delivery.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from data_quality_agent.simulator.models import (
    PipelineDefinition,
    PipelineRun,
    PipelineStatus,
    QualityRule,
    QualityStatus,
    RuleKind,
)

# Source states, as reported by the producing team on the Orders Platform, in which a retry may run.
AVAILABLE_SOURCE_STATUSES = frozenset({"operational", "degraded"})
MAX_SOURCE_STATUS_AGE = timedelta(hours=24)
# Rules about the batch as a whole: holding records back cannot fix them.
BATCH_LEVEL_RULES = frozenset({RuleKind.MIN_ROWS, RuleKind.FRESHNESS})


class PolicyDenied(Exception):
    """The action is not allowed now; the message tells the agent why."""


def check_retry(
    *, incident_kind: str | None, run: PipelineRun, pipeline: PipelineDefinition,
    retries_done: int, source_status: str | None, source_status_as_of: str | None,
) -> None:
    """Retry only from an available source snapshot no more than 24 hours old."""
    if incident_kind != "pipeline_failure" or run.pipeline_status != PipelineStatus.FAILED:
        raise PolicyDenied("A retry applies only to a failed pipeline run, not to data that failed the rules.")
    allowed = pipeline.remediation.max_automatic_retries
    if retries_done >= allowed:
        raise PolicyDenied(f"The pipeline allows {allowed} automatic retries per incident; {retries_done} already ran.")
    if source_status is None:
        raise PolicyDenied("The source status could not be read from the Orders Platform.")
    if source_status not in AVAILABLE_SOURCE_STATUSES:
        raise PolicyDenied(f"The Orders Platform reports the source as '{source_status}'; wait until it is available.")
    freshness = source_status_freshness(source_status_as_of)
    if not freshness["fresh"]:
        raise PolicyDenied(f"The source status snapshot is not fresh enough to retry: {freshness['reason']}")


def source_status_freshness(
    status_as_of: str | None, *, now: datetime | None = None,
) -> dict[str, Any]:
    """Assess whether a source snapshot is recent enough for an automatic retry."""
    if status_as_of is None:
        return {
            "fresh": False,
            "age_seconds": None,
            "max_age_seconds": int(MAX_SOURCE_STATUS_AGE.total_seconds()),
            "reason": "snapshot timestamp is missing",
        }
    try:
        timestamp = datetime.fromisoformat(status_as_of.replace("Z", "+00:00"))
    except ValueError:
        return {
            "fresh": False,
            "age_seconds": None,
            "max_age_seconds": int(MAX_SOURCE_STATUS_AGE.total_seconds()),
            "reason": "snapshot timestamp is invalid",
        }
    if timestamp.tzinfo is None:
        return {
            "fresh": False,
            "age_seconds": None,
            "max_age_seconds": int(MAX_SOURCE_STATUS_AGE.total_seconds()),
            "reason": "snapshot timestamp has no timezone",
        }
    current_time = now or datetime.now(timezone.utc)
    age_seconds = (current_time.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)).total_seconds()
    fresh = 0 <= age_seconds <= MAX_SOURCE_STATUS_AGE.total_seconds()
    reason = (
        "snapshot is in the future" if age_seconds < 0 else
        "snapshot is older than 24 hours" if not fresh else
        "snapshot is recent"
    )
    return {
        "fresh": fresh,
        "age_seconds": round(age_seconds, 1),
        "max_age_seconds": int(MAX_SOURCE_STATUS_AGE.total_seconds()),
        "reason": reason,
    }


def plan_quarantine(*, run: PipelineRun, pipeline: PipelineDefinition) -> dict[int, list[str]]:
    """Positions of the records to hold back, with the rules each one failed."""
    if run.pipeline_status != PipelineStatus.BLOCKED or run.quality_status != QualityStatus.FAIL:
        raise PolicyDenied("Quarantine applies only to a batch blocked by the quality rules.")
    limit = pipeline.remediation.max_quarantine_fraction
    if limit <= 0:
        raise PolicyDenied(f"Pipeline '{pipeline.pipeline_id}' does not allow quarantine.")
    rules = {rule.rule_id: rule for rule in pipeline.rules}
    positions: dict[int, list[str]] = {}
    for finding in run.findings:
        rule = rules.get(finding.rule_id)
        if rule is None or rule.kind in BATCH_LEVEL_RULES or not finding.row_indexes:
            raise PolicyDenied(f"Rule '{finding.rule_id}' concerns the whole batch; holding records back cannot fix it.")
        if rule.kind == RuleKind.UNIQUE:
            if rule.field is None:
                raise PolicyDenied(f"Rule '{finding.rule_id}' has no key field for safe deduplication.")
            first_by_key: dict[str, dict[str, Any]] = {}
            for record in run.input_records:
                key = json.dumps(record.get(rule.field), sort_keys=True)
                first = first_by_key.setdefault(key, record)
                if record != first:
                    raise PolicyDenied(
                        f"Rule '{finding.rule_id}' found conflicting records with the same key; "
                        "they need source-owner review."
                    )
        for index in finding.row_indexes:
            positions.setdefault(index, []).append(finding.rule_id)
    if not positions:
        raise PolicyDenied("No failed row-level records are available to quarantine.")
    total = len(run.records)
    if not total or len(positions) / total > limit:
        raise PolicyDenied(
            f"{len(positions)} of {total} records failed; the pipeline allows holding back at most {limit:.0%}."
        )
    return positions


def check_failed_record_disposition(*, current_status: str, target_status: str) -> None:
    """Authorize a human-approved disposition without allowing approval to override policy."""
    if current_status != "held":
        raise PolicyDenied("Only a held failed record can be released or discarded.")
    if target_status not in {"released", "discarded"}:
        raise PolicyDenied("A failed record may only be released or discarded.")


def check_rule_threshold_change(*, rule: QualityRule, attribute: str, value: int) -> None:
    """Authorize only bounded dataset-level thresholds; approval cannot broaden this allowlist."""
    kind = rule.kind
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyDenied("Rule threshold values must be integers.")
    if kind == RuleKind.MIN_ROWS and attribute == "minimum_count":
        if not 1 <= value <= 1000:
            raise PolicyDenied("The minimum row threshold must be between 1 and 1000.")
        return
    if kind == RuleKind.FRESHNESS and attribute == "maximum_delay_minutes":
        if not 0 <= value <= 1440:
            raise PolicyDenied("The freshness threshold must be between 0 and 1440 minutes.")
        return
    raise PolicyDenied("Only the minimum-row and freshness thresholds may be changed.")
