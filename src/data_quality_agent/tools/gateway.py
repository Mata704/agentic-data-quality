"""Tool gateway: the single path for every tool call, local, action or through the MCP server.

The hooks that decide and filter (allowlist, budget, pinning, size, trust) are in harness/hooks.py.
Every call is written to the local `tool_calls` audit table, including blocked and failed ones,
with the source of the tool. An action denied by its policy (harness/policies.py) is a blocked call.
The external MCP server is never written to.
"""

from __future__ import annotations

import json
import time
from typing import Any

from pydantic import ValidationError, validate_call

from data_quality_agent.harness.hooks import (
    MAX_CALLS_PER_SESSION,
    ToolSession,
    after_tool,
    before_tool,
)
from data_quality_agent.harness.policies import PolicyDenied, source_status_freshness
from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.tools.actions import RemediationActions
from data_quality_agent.tools.catalog import AGENTS, CATALOG, ToolSpec
from data_quality_agent.tools.data_tools import DataQualityTools, ToolInputError
from data_quality_agent.tools.platform_client import PlatformClient, RemoteToolError

MAX_AUDIT_DETAIL_CHARS = 4_000
MAX_AUDIT_LIST_ITEMS = 20
_AUDIT_FIELDS = frozenset({
    "run_id", "pipeline_id", "pipeline_version", "source_system", "source_dataset", "status",
    "quality_status", "record_count", "delay_minutes", "stages", "stage", "started_at",
    "finished_at", "missing_columns", "unexpected_columns", "has_incident", "incident", "workflow",
    "latest_run_id", "updated_at", "kind", "failed_rule_ids", "ref", "tool_ref", "action", "action_id",
    "previous_run_id", "new_run_id", "pipeline_status", "records_delivered", "source_status", "rule_id",
    "rule_name", "severity", "field", "affected_rows", "row_indexes", "runbook", "runbooks",
    "applicable", "id", "title", "version", "eligible", "reason", "row_count", "held_count",
    "quarantine_fraction", "limit", "records_remaining", "positions", "position", "rule_ids",
    "disposition", "duplicate_classification", "status_as_of", "retry_freshness", "fresh",
    "age_seconds", "max_age_seconds", "system_id", "contract_version", "delivery_schedule",
    "freshness_sla_minutes", "expected_daily_rows_min", "columns", "column", "name", "type",
    "nullable", "allowed_values", "changes", "change_id", "change_type", "announced_at",
    "effective_from", "matching", "truncated", "lines", "time", "level", "baseline_run_id",
    "record_counts", "columns_added", "columns_removed", "expected_columns", "runs", "minimum", "maximum",
    "minimum_count", "maximum_delay_minutes", "types", "null_count", "distinct_values",
    "present_in_rows", "expected", "rules", "disabled_general_rules", "origin",
    "adjustment_reason", "refreshed_at",
})
_AUDIT_PRIMITIVE_LISTS = frozenset({
    "missing_columns", "unexpected_columns", "failed_rule_ids", "row_indexes", "rule_ids",
    "allowed_values", "columns_added", "columns_removed", "expected_columns",
})


class ToolGateway:
    def __init__(
        self,
        tools: DataQualityTools,
        audit: AuditRepository,
        agent: str,
        *,
        platform: PlatformClient | None = None,
        actions: RemediationActions | None = None,
        run_id: str | None = None,
        max_calls: int = MAX_CALLS_PER_SESSION,
    ) -> None:
        if agent not in AGENTS:
            raise ValueError(f"Unknown agent '{agent}'. Expected one of: {', '.join(AGENTS)}.")
        self.tools = tools
        self.audit = audit
        self.platform = platform
        self.actions = actions
        self.session = ToolSession(agent=agent, run_id=run_id, max_calls=max_calls)
        if actions is not None:
            actions.set_source_status_reader(self._read_source_status)

    async def _read_source_status(self, system_id: str) -> dict[str, Any]:
        return await self.call("get_source_status", {"system_id": system_id})

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        self.session.calls += 1
        spec = CATALOG.get(name)

        reason = before_tool(
            self.session, name, spec, arguments,
            platform=self.platform, actions_enabled=self.actions is not None,
        )
        if reason is not None or spec is None:
            self._record(name, spec, arguments, "blocked", reason or "", started)
            return {"status": "blocked", "reason": reason}

        try:
            result = await self._execute(spec, arguments)
        except PolicyDenied as denied:
            result = after_tool(spec, {"status": "blocked", "reason": f"Policy: {denied}"})
            self._record(name, spec, arguments, "blocked", result.get("reason", ""), started)
            return result
        except (ToolInputError, ValidationError, RemoteToolError) as error:
            detail = _validation_message(error) if isinstance(error, ValidationError) else str(error)
            result = after_tool(spec, {"error": detail})
            self._record(name, spec, arguments, "error", result.get("error", ""), started)
            return result
        except Exception as error:
            self._record(name, spec, arguments, "error", f"{type(error).__name__}: {error}", started)
            return {"error": f"Tool '{name}' failed with an internal error; report it instead of retrying."}

        if spec.source == "mcp" and name == "get_source_status" and "error" not in result:
            result = {
                **result,
                "retry_freshness": source_status_freshness(
                    result.get("status_as_of") if isinstance(result.get("status_as_of"), str) else None,
                ),
            }
        result = after_tool(spec, result)
        outcome = "error" if "error" in result else "ok"
        detail = result.get("error", "") if outcome == "error" else _audit_detail(result)
        call_id = self._record(name, spec, arguments, outcome, detail, started)
        return {**result, "tool_ref": f"tool:{call_id}"} if outcome == "ok" else result

    async def _execute(self, spec: ToolSpec, arguments: dict[str, Any]) -> dict[str, Any]:
        if spec.action:
            assert self.actions is not None  # checked by before_tool
            return await validate_call(getattr(self.actions, spec.name))(**arguments)
        if spec.source == "local":
            return validate_call(getattr(self.tools, spec.name))(**arguments)
        assert self.platform is not None  # checked by before_tool
        return await self.platform.call(spec.name, arguments)

    def _record(
        self, name: str, spec: ToolSpec | None, arguments: dict[str, Any], outcome: str, detail: str,
        started: float,
    ) -> int:
        run_id = arguments.get("run_id")
        return self.audit.record(
            agent=self.session.agent,
            tool=name,
            source=spec.source if spec else None,
            arguments=arguments,
            run_id=run_id if isinstance(run_id, str) else self.session.run_id,
            outcome=outcome,  # type: ignore[arg-type]
            detail=detail,
            duration_ms=round((time.perf_counter() - started) * 1000),
        )


def _validation_message(error: ValidationError) -> str:
    problems = [f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors()]
    return "Invalid arguments: " + "; ".join(problems)


def _audit_detail(result: dict[str, Any]) -> str:
    """Keep useful tool evidence in audit logs without storing free text or record values."""
    snapshot = _audit_value(result)
    if not snapshot:
        return ""
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)
    if len(encoded) <= MAX_AUDIT_DETAIL_CHARS:
        return encoded
    return json.dumps({
        "audit_capture": "truncated",
        "top_level_fields": sorted(snapshot),
    }, ensure_ascii=False)


def _audit_value(value: Any, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {
            item_key: _audit_value(item, item_key)
            for item_key, item in value.items()
            if item_key in _AUDIT_FIELDS
        }
    if isinstance(value, (list, tuple)):
        items = list(value)[:MAX_AUDIT_LIST_ITEMS]
        if key in _AUDIT_PRIMITIVE_LISTS:
            return [item for item in items if isinstance(item, (str, int, float, bool)) or item is None]
        return [
            projected for item in items
            if isinstance(item, dict) and (projected := _audit_value(item))
        ]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return None
