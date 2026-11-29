"""Persist concise, evidence-backed incident context without treating it as proof."""

from collections.abc import Callable

from data_quality_agent.constants import DEFAULT_MEMORY_VALID_DAYS, MAX_MEMORY_CONTENT_LENGTH
from data_quality_agent.harness.hooks import contains_personal_data
from data_quality_agent.harness.specialists import InvestigationReport, Observed, SpecialistOutput
from data_quality_agent.persistence.memory import MemoryRepository
from data_quality_agent.persistence.repository import RunRepository
from data_quality_agent.tools.gateway import ToolGateway


class IncidentMemoryWriter:
    def __init__(self, runs: RunRepository, on_step: Callable[[str, str, str], None]) -> None:
        self.runs = runs
        self.on_step = on_step

    async def persist(
        self, run_id: str, reports: list[SpecialistOutput], observed: Observed, gateway: ToolGateway,
    ) -> None:
        report = next(
            (item for item in reversed(reports) if isinstance(item, InvestigationReport)),
            None,
        )
        if report is None:
            return

        source_ref = next(
            (
                ref for ref in report.evidence_refs
                if ref.startswith("tool:")
                and observed.ref_tools.get(ref) not in {
                    "get_relevant_memory", "remember_incident_context", "invalidate_incident_memory",
                }
            ),
            None,
        )
        if source_ref is None:
            self.on_step(
                "investigation", "tool",
                "remember_incident_context: skipped; no cited current-run tool_ref is available.",
            )
            return

        summary = self.runs.get_summary(run_id)
        if summary is None:
            self.on_step("investigation", "tool", "remember_incident_context: skipped; run summary is unavailable.")
            return
        content = f"Previous {report.cause_code} incident finding: {report.summary.strip()}"
        if not self._safe_content(content):
            findings_result = observed.tool_results.get("get_quality_findings", {})
            failed = findings_result.get("failed", [])
            rule_ids = sorted({
                finding["rule_id"]
                for finding in failed
                if isinstance(finding, dict) and isinstance(finding.get("rule_id"), str)
            }) if isinstance(failed, list) else []
            compact_facts = [f"Previous incident category: {report.cause_code}."]
            if rule_ids:
                compact_facts.append(f"Failed rules: {', '.join(rule_ids)}.")
            compact_facts.append(
                f"Run status: {summary.status}; quality status: {summary.quality_status.value}."
            )
            content = " ".join(compact_facts)
            self.on_step(
                "investigation", "tool",
                "remember_incident_context: using compact evidence-backed facts because the report summary "
                "is too long or contains personal data.",
            )
        if not self._safe_content(content):
            self.on_step("investigation", "tool", "remember_incident_context: skipped; compact facts are not safe.")
            return

        repository = MemoryRepository(self.runs.database)
        existing = repository.list_for_pipeline(summary.pipeline_id)
        if any(memory.content == content and memory.invalidated_at is not None for memory in existing):
            self.on_step("investigation", "tool", "remember_incident_context: skipped; this note was invalidated.")
            return
        active = repository.list_for_pipeline(summary.pipeline_id, active_only=True)
        if any(memory.content == content for memory in active):
            self.on_step("investigation", "tool", "remember_incident_context: active note already exists.")
            return

        result = await gateway.call(
            "remember_incident_context",
            {
                "run_id": run_id,
                "content": content,
                "source_ref": source_ref,
                "valid_days": DEFAULT_MEMORY_VALID_DAYS,
            },
        )
        outcome = result.get(
            "error", result.get("reason", result.get("ref", result.get("status", "unavailable"))),
        )
        self.on_step("investigation", "tool", f"remember_incident_context: {outcome}")

    @staticmethod
    def _safe_content(content: str) -> bool:
        return len(content) <= MAX_MEMORY_CONTENT_LENGTH and not contains_personal_data(content)
