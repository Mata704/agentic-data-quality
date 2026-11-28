"""The two automatic actions offered to the remediation agent.

Each one checks its policy (harness/policies.py) in code before anything runs; the agent only asks.
They create a new attempt of the same incident, which goes through every quality rule again, and
return its status and counts, never records.
"""

# No `from __future__ import annotations`: pydantic's validate_call reads these annotations at runtime.
from collections.abc import Awaitable, Callable
from typing import Any, Protocol


class ActionExecutor(Protocol):
    def source_system(self, run_id: str) -> str | None: ...

    def retry_ingestion(
        self, run_id: str, *, requested_by: str, source_status: str | None,
        source_status_as_of: str | None,
    ) -> dict[str, Any]: ...

    def schedule_retry_ingestion(
        self, run_id: str, *, requested_by: str, source_status: str | None,
        source_status_as_of: str | None, session_id: str | None,
    ) -> dict[str, Any]: ...

    def quarantine_failed_records(self, run_id: str, *, requested_by: str) -> dict[str, Any]: ...

    def schedule_quarantine(
        self, run_id: str, *, requested_by: str, session_id: str | None,
    ) -> dict[str, Any]: ...


SourceStatusReader = Callable[[str], Awaitable[dict[str, Any]]]


class RemediationActions:
    def __init__(
        self, executor: ActionExecutor, *,
        requested_by: str = "remediation",
        session_id: str | None = None,
        on_action_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.executor = executor
        self.requested_by = requested_by
        self.session_id = session_id
        self.on_action_result = on_action_result
        self._source_status_reader: SourceStatusReader | None = None

    def set_source_status_reader(self, reader: SourceStatusReader) -> None:
        self._source_status_reader = reader

    async def retry_ingestion(self, run_id: str) -> dict[str, Any]:
        """Schedule a retry only for a failed pipeline run when its source is operational or degraded
        and the retry budget remains. Never use this for a quality-blocked batch. Returns immediately;
        the team resumes when the result is available."""
        status, status_as_of = await self._source_status(run_id)
        return self._done(
            self.executor.schedule_retry_ingestion(
                run_id, requested_by=self.requested_by, source_status=status,
                source_status_as_of=status_as_of, session_id=self.session_id,
            ),
        )

    async def quarantine_failed_records(self, run_id: str) -> dict[str, Any]:
        """Exclude row-level failures, including exact duplicate copies, from the next delivery and
        rerun every quality rule on the rest. Allowed only within the pipeline's limit, measured over
        distinct failed rows, and when no batch-level rule failed. Conflicting duplicates are denied.
        Excluded records remain held for human review; this does not permanently delete them.
        Returns the pending action."""
        return self._done(self.executor.schedule_quarantine(
            run_id, requested_by=self.requested_by, session_id=self.session_id,
        ))

    async def _source_status(self, run_id: str) -> tuple[str | None, str | None]:
        system = self.executor.source_system(run_id)
        if system is None or self._source_status_reader is None:
            return None, None
        result = await self._source_status_reader(system)
        if "error" in result or result.get("status") == "blocked":
            return None, None
        status = result.get("status")
        status_as_of = result.get("status_as_of")
        return (
            status if isinstance(status, str) else None,
            status_as_of if isinstance(status_as_of, str) else None,
        )

    def _done(self, result: dict[str, Any]) -> dict[str, Any]:
        if self.on_action_result is not None:
            self.on_action_result(result)
        return result
