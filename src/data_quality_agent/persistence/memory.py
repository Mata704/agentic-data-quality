"""Short-lived, evidence-linked cross-incident memory for specialist agents."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from data_quality_agent.constants import MAX_MEMORY_CONTENT_LENGTH
from data_quality_agent.harness.hooks import contains_personal_data
from data_quality_agent.harness.policies import PolicyDenied
from data_quality_agent.persistence.database import Database
from data_quality_agent.persistence.models import IncidentMemory
from data_quality_agent.persistence.repository import RunRepository


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.runs = RunRepository(database)

    def add(
        self, *, run_id: str, content: str, source_ref: str, created_by: str, valid_days: int,
    ) -> IncidentMemory:
        summary = self.runs.get_summary(run_id)
        if summary is None:
            raise PolicyDenied("Memory can only be linked to a known pipeline run.")
        if not content.strip() or len(content) > MAX_MEMORY_CONTENT_LENGTH:
            raise ValueError("Memory must contain 1 to 500 characters.")
        if not 1 <= valid_days <= 365:
            raise ValueError("Memory validity must be between 1 and 365 days.")
        if not created_by.strip():
            raise ValueError("A memory author is required.")
        if contains_personal_data(content):
            raise PolicyDenied("Memory cannot contain detected personal data.")
        if not source_ref.startswith("tool:"):
            raise PolicyDenied("Memory provenance must reference a successful tool result.")
        try:
            call_id = int(source_ref.removeprefix("tool:"))
        except ValueError as error:
            raise PolicyDenied("Memory provenance must reference a successful tool result.") from error
        now = _now()
        valid_until = now + timedelta(days=valid_days)
        with self.database.transaction() as connection:
            evidence = connection.execute(
                "SELECT 1 FROM tool_calls t JOIN incident_attempts a ON a.run_id = t.run_id "
                "WHERE t.call_id = ? AND t.outcome = 'ok' AND a.incident_id = "
                "(SELECT incident_id FROM incident_attempts WHERE run_id = ?) LIMIT 1",
                (call_id, run_id),
            ).fetchone()
            if evidence is None:
                raise PolicyDenied("The cited successful tool result is not evidence from this incident.")
            try:
                cursor = connection.execute(
                    "INSERT INTO incident_memories "
                    "(pipeline_id, content, source_ref, created_by, created_at, valid_until) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (summary.pipeline_id, content.strip(), source_ref, created_by.strip(),
                     now.isoformat(), valid_until.isoformat()),
                )
                memory_id = int(cursor.lastrowid)
            except sqlite3.IntegrityError:
                row = connection.execute(
                    "SELECT memory_id FROM incident_memories "
                    "WHERE pipeline_id = ? AND source_ref = ? AND content = ?",
                    (summary.pipeline_id, source_ref, content.strip()),
                ).fetchone()
                memory_id = int(row["memory_id"])
        memory = self.get(memory_id)
        if memory.invalidated_at is not None:
            raise PolicyDenied("This memory was invalidated; the same evidence cannot restore it.")
        return memory

    def invalidate_by_user(
        self, memory_id: int, *, pipeline_id: str, reason: str, invalidated_by: str,
    ) -> IncidentMemory:
        return self._invalidate(
            memory_id, pipeline_id=pipeline_id, reason=reason,
            invalidated_by=invalidated_by, invalidated_by_type="user",
        )

    def invalidate_by_agent(
        self, memory_id: int, *, run_id: str, reason: str, source_ref: str, invalidated_by: str,
    ) -> IncidentMemory:
        summary = self.runs.get_summary(run_id)
        if summary is None:
            raise PolicyDenied("Invalidation requires a known pipeline run.")
        if invalidated_by != "investigation":
            raise PolicyDenied("Only the investigation agent can invalidate memory.")
        if not source_ref.startswith("tool:"):
            raise PolicyDenied("Invalidation requires a successful current-run tool result.")
        try:
            call_id = int(source_ref.removeprefix("tool:"))
        except ValueError as error:
            raise PolicyDenied("Invalidation requires a successful current-run tool result.") from error
        return self._invalidate(
            memory_id, pipeline_id=summary.pipeline_id, reason=reason, invalidated_by=invalidated_by,
            invalidated_by_type="agent", run_id=run_id, source_ref=source_ref, call_id=call_id,
        )

    def _invalidate(
        self, memory_id: int, *, pipeline_id: str, reason: str, invalidated_by: str,
        invalidated_by_type: Literal["agent", "user"], run_id: str | None = None,
        source_ref: str | None = None, call_id: int | None = None,
    ) -> IncidentMemory:
        if not reason.strip() or len(reason) > MAX_MEMORY_CONTENT_LENGTH:
            raise ValueError("An invalidation reason of 1 to 500 characters is required.")
        if not invalidated_by.strip() or len(invalidated_by) > 100:
            raise ValueError("An invalidation author of 1 to 100 characters is required.")
        if contains_personal_data(reason):
            raise PolicyDenied("The invalidation reason cannot contain detected personal data.")
        with self.database.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT pipeline_id, invalidated_at, valid_until FROM incident_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise PolicyDenied(f"Unknown memory '{memory_id}'.")
            if row["pipeline_id"] != pipeline_id:
                raise PolicyDenied("Memory belongs to a different pipeline.")
            if row["invalidated_at"] is not None:
                raise PolicyDenied("This memory was already invalidated.")
            if invalidated_by_type == "agent":
                if datetime.fromisoformat(row["valid_until"]) <= _now():
                    raise PolicyDenied("The agent can only invalidate active memories.")
                evidence = connection.execute(
                    "SELECT 1 FROM tool_calls WHERE call_id = ? AND run_id = ? "
                    "AND agent = 'investigation' AND outcome = 'ok' "
                    "AND tool NOT IN ('get_relevant_memory', 'remember_incident_context', "
                    "'invalidate_incident_memory')",
                    (call_id, run_id),
                ).fetchone()
                if evidence is None:
                    raise PolicyDenied("Invalidation requires a successful current-run evidence tool.")
            connection.execute(
                "UPDATE incident_memories SET invalidated_at = ?, invalidated_by_type = ?, "
                "invalidated_by = ?, invalidation_reason = ?, invalidation_source_ref = ?, "
                "invalidation_run_id = ? WHERE memory_id = ?",
                (_now().isoformat(), invalidated_by_type, invalidated_by.strip(), reason.strip(),
                 source_ref, run_id, memory_id),
            )
        return self.get(memory_id)

    def get(self, memory_id: int) -> IncidentMemory:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM incident_memories WHERE memory_id = ?", (memory_id,),
            ).fetchone()
        if row is None:
            raise ValueError(f"Unknown memory '{memory_id}'.")
        return IncidentMemory.model_validate(dict(row))

    def active_for_pipeline(self, pipeline_id: str, *, limit: int = 5) -> list[IncidentMemory]:
        return self.list_for_pipeline(pipeline_id, active_only=True, limit=limit)

    def list_for_pipeline(
        self, pipeline_id: str, *, active_only: bool = False, limit: int | None = None,
    ) -> list[IncidentMemory]:
        return self._list(pipeline_id=pipeline_id, active_only=active_only, limit=limit)

    def list_all(self, *, active_only: bool = False, limit: int | None = None) -> list[IncidentMemory]:
        return self._list(pipeline_id=None, active_only=active_only, limit=limit)

    def _list(
        self, *, pipeline_id: str | None, active_only: bool, limit: int | None,
    ) -> list[IncidentMemory]:
        query = "SELECT * FROM incident_memories"
        params: list[str | int] = []
        if pipeline_id is not None:
            query += " WHERE pipeline_id = ?"
            params.append(pipeline_id)
        if active_only:
            query += " AND " if pipeline_id is not None else " WHERE "
            query += "valid_until > ? AND invalidated_at IS NULL"
            params.append(_now().isoformat())
        query += " ORDER BY created_at DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with self.database.transaction() as connection:
            rows = connection.execute(query, params).fetchall()
        return [IncidentMemory.model_validate(dict(row)) for row in rows]

    @staticmethod
    def as_evidence(memories: list[IncidentMemory]) -> list[dict[str, Any]]:
        return [
            {
                "ref": f"memory:{memory.memory_id}",
                "content": memory.content,
                "source_ref": memory.source_ref,
                "created_at": memory.created_at.isoformat(),
                "valid_until": memory.valid_until.isoformat(),
            }
            for memory in memories
        ]
