"""Stable incident identity, linked correction attempts and agent reports."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from data_quality_agent.harness.orchestrator import OrchestrationResult
from data_quality_agent.persistence.database import Database
from data_quality_agent.persistence.models import AgentSession, AgentStep, IncidentState, IncidentWorkflow, RunSummary
from data_quality_agent.persistence.repository import RunRepository


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class IncidentRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def register(self, run_id: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO incident_workflows VALUES (?, ?, 'awaiting_correction', ?)",
                (run_id, run_id, _now()),
            )
            connection.execute("INSERT INTO incident_attempts VALUES (?, ?, NULL)", (run_id, run_id))

    def get_for_run(self, run_id: str) -> IncidentWorkflow | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT w.* FROM incident_workflows w JOIN incident_attempts a USING (incident_id) "
                "WHERE a.run_id = ?", (run_id,),
            ).fetchone()
        return IncidentWorkflow.model_validate(dict(row)) if row else None

    def list_attempts(self, incident_id: str) -> list[RunSummary]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT run_id FROM incident_attempts WHERE incident_id = ? ORDER BY rowid",
                (incident_id,),
            ).fetchall()
        runs = RunRepository(self.database)
        summaries = []
        for row in rows:
            summary = runs.get_summary(row["run_id"])
            if summary is None:
                raise RuntimeError("An incident attempt has no pipeline run.")
            summaries.append(summary)
        return summaries

    def claim_correction(self, incident: IncidentWorkflow) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE incident_workflows SET status = 'correcting', updated_at = ? "
                "WHERE incident_id = ? AND latest_run_id = ? "
                "AND status IN ('awaiting_correction', 'unresolved', 'analysis_failed') "
                "AND NOT EXISTS (SELECT 1 FROM agent_sessions WHERE run_id = latest_run_id AND status = 'running')",
                (_now(), incident.incident_id, incident.latest_run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("The incident changed, is being processed, or is already resolved. Refresh the page.")

    def add_attempt(self, incident_id: str, run_id: str, reason: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO incident_attempts VALUES (?, ?, ?)", (run_id, incident_id, reason),
            )
            connection.execute(
                "UPDATE incident_workflows SET latest_run_id = ?, updated_at = ? WHERE incident_id = ?",
                (run_id, _now(), incident_id),
            )

    def find_action_attempt(self, incident_id: str, action: str, requested_by: str) -> str | None:
        reason = f"Automatic action '{action}' requested by agent {requested_by}."
        legacy_reason = f"Ação automática '{action}' pedida pelo agente {requested_by}."
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT run_id FROM incident_attempts "
                "WHERE incident_id = ? AND correction_reason IN (?, ?) ORDER BY rowid DESC LIMIT 1",
                (incident_id, reason, legacy_reason),
            ).fetchone()
        return row["run_id"] if row else None

    def set_status(self, incident_id: str, status: IncidentState, *, run_id: str) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE incident_workflows SET status = ?, updated_at = ? "
                "WHERE incident_id = ? AND latest_run_id = ?",
                (status, _now(), incident_id, run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("This attempt is no longer the incident's latest attempt.")

    def release_correction(self, incident_id: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE incident_workflows SET status = 'awaiting_correction', updated_at = ? "
                "WHERE incident_id = ? AND status = 'correcting'", (_now(), incident_id),
            )

    def start_session(self, session_id: str, run_id: str, selected_model: str | None = None) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE incident_workflows SET status = 'investigating', updated_at = ? "
                "WHERE latest_run_id = ? AND status IN ('awaiting_correction', 'unresolved', 'analysis_failed')",
                (_now(), run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("This incident is already being processed or the attempt changed.")
            connection.execute(
                "INSERT INTO agent_sessions (session_id, run_id, status, started_at, active_since, selected_model) "
                "VALUES (?, ?, 'running', ?, ?, ?)",
                (session_id, run_id, _now(), _now(), selected_model),
            )

    def session_model(self, session_id: str) -> str | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT selected_model FROM agent_sessions WHERE session_id = ?", (session_id,),
            ).fetchone()
        if row is None:
            raise ValueError("The investigation was not found.")
        return row["selected_model"]

    def session_outcome(self, session_id: str) -> OrchestrationResult | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT outcome_json FROM agent_sessions WHERE session_id = ?", (session_id,),
            ).fetchone()
        if row is None:
            raise ValueError("The investigation was not found.")
        return (
            OrchestrationResult.model_validate_json(row["outcome_json"])
            if row["outcome_json"] else None
        )

    def set_legacy_session_model(self, session_id: str, selected_model: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE agent_sessions SET selected_model = ? WHERE session_id = ? AND selected_model IS NULL",
                (selected_model, session_id),
            )
            row = connection.execute(
                "SELECT selected_model FROM agent_sessions WHERE session_id = ?", (session_id,),
            ).fetchone()
            if row is None or row["selected_model"] != selected_model:
                raise ValueError("The investigation is already linked to another model. Refresh the page.")

    def append_step(self, session_id: str, agent: str, kind: str, message: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO agent_steps (session_id, timestamp, agent, kind, message) VALUES (?, ?, ?, ?, ?)",
                (session_id, _now(), agent, kind, message),
            )

    def pause_session(self, session_id: str, incident_id: str, run_id: str, outcome: OrchestrationResult) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE incident_workflows SET status = 'waiting_for_action', updated_at = ? "
                "WHERE incident_id = ? AND latest_run_id = ? AND status = 'investigating'",
                (_now(), incident_id, run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("The incident changed before waiting for the action.")
            cursor = connection.execute(
                "UPDATE agent_sessions SET status = 'waiting', outcome_json = ? "
                "WHERE session_id = ? AND status = 'running'", (outcome.model_dump_json(), session_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("The session is not active.")

    def resume_session(self, session_id: str, incident_id: str, run_id: str) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE incident_workflows SET status = 'investigating', updated_at = ? "
                "WHERE incident_id = ? AND latest_run_id = ? "
                "AND status IN ('waiting_for_action', 'analysis_failed')",
                (_now(), incident_id, run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("The incident is not available to resume.")
            cursor = connection.execute(
                "UPDATE agent_sessions SET status = 'running', outcome_json = NULL, active_since = ? "
                "WHERE session_id = ? AND status = 'waiting'", (_now(), session_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("The session is not waiting for an action.")

    def waiting_session_for_result(self, incident_id: str, run_id: str) -> str | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT s.session_id FROM agent_sessions s JOIN incident_actions a "
                "ON a.session_id = s.session_id WHERE a.incident_id = ? AND a.result_run_id = ? "
                "AND a.status = 'executed' AND s.status = 'waiting' ORDER BY a.action_id DESC LIMIT 1",
                (incident_id, run_id),
            ).fetchone()
        return row["session_id"] if row else None

    def finish_session(
        self, session_id: str, *, outcome: OrchestrationResult | None = None, error: str | None = None,
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE agent_sessions SET status = ?, finished_at = ?, outcome_json = ?, error = ? "
                "WHERE session_id = ?",
                ("failed" if error else "completed", _now(),
                 outcome.model_dump_json() if outcome else None, error, session_id),
            )

    def recover_stale_sessions(self, incident_id: str, *, stale_before: datetime) -> int:
        """Recover abandoned sessions, preserving those with a pending or completed action."""
        with self.database.transaction() as connection:
            waiting = connection.execute(
                "UPDATE agent_sessions SET status = 'waiting' "
                "WHERE status = 'running' AND COALESCE(active_since, started_at) < ? "
                "AND run_id IN (SELECT run_id FROM incident_attempts WHERE incident_id = ?) "
                "AND EXISTS (SELECT 1 FROM incident_actions a WHERE a.session_id = agent_sessions.session_id "
                "AND a.status IN ('running', 'executed'))",
                (stale_before.isoformat(), incident_id),
            ).rowcount
            cursor = connection.execute(
                "UPDATE agent_sessions SET status = 'failed', finished_at = ?, error = ? "
                "WHERE status = 'running' AND COALESCE(active_since, started_at) < ? AND run_id IN "
                "(SELECT run_id FROM incident_attempts WHERE incident_id = ?)",
                (_now(), "Investigation interrupted; explicitly resumed by an operator.",
                 stale_before.isoformat(), incident_id),
            )
            if waiting:
                connection.execute(
                    "UPDATE incident_workflows SET status = 'waiting_for_action', updated_at = ? "
                    "WHERE incident_id = ? AND status = 'investigating'",
                    (_now(), incident_id),
                )
            elif cursor.rowcount:
                connection.execute(
                    "UPDATE incident_workflows SET status = 'analysis_failed', updated_at = ? "
                    "WHERE incident_id = ? AND status = 'investigating'",
                    (_now(), incident_id),
                )
            return waiting + cursor.rowcount

    def has_active_session(self, incident_id: str) -> bool:
        with self.database.transaction() as connection:
            return connection.execute(
                "SELECT 1 FROM agent_sessions s JOIN incident_attempts a USING (run_id) "
                "WHERE a.incident_id = ? AND s.status = 'running' LIMIT 1",
                (incident_id,),
            ).fetchone() is not None

    def list_sessions(self, run_id: str) -> list[AgentSession]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM agent_sessions WHERE run_id = ? ORDER BY rowid", (run_id,),
            ).fetchall()
        return [
            AgentSession(
                **{key: row[key] for key in row.keys() if key != "outcome_json"},
                outcome=json.loads(row["outcome_json"]) if row["outcome_json"] else None,
            )
            for row in rows
        ]

    def list_steps(self, session_id: str) -> list[AgentStep]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT timestamp, agent, kind, message FROM agent_steps WHERE session_id = ? ORDER BY step_id",
                (session_id,),
            ).fetchall()
        return [AgentStep.model_validate(dict(row)) for row in rows]
