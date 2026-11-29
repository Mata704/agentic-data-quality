"""SQLite connection handling and explicit, versioned schema migrations."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from data_quality_agent.constants import DEFAULT_DATABASE as DEFAULT_DATABASE

# Each migration runs once, in order, inside one transaction. Never edit an applied one; add a new one.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE pipelines (
        pipeline_id TEXT NOT NULL,
        version TEXT NOT NULL,
        name TEXT NOT NULL,
        definition_json TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        PRIMARY KEY (pipeline_id, version)
    );
    CREATE TABLE pipeline_runs (
        run_id TEXT PRIMARY KEY,
        pipeline_id TEXT NOT NULL,
        pipeline_version TEXT NOT NULL,
        scenario_id TEXT NOT NULL,
        seed INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'blocked', 'failed')),
        quality_status TEXT NOT NULL DEFAULT 'not_run',
        record_count INTEGER NOT NULL DEFAULT 0,
        delay_minutes INTEGER NOT NULL DEFAULT 0,
        observed_columns_json TEXT NOT NULL DEFAULT '[]',
        errors_json TEXT NOT NULL DEFAULT '[]',
        destination TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        FOREIGN KEY (pipeline_id, pipeline_version) REFERENCES pipelines (pipeline_id, version)
    );
    CREATE INDEX pipeline_runs_by_pipeline ON pipeline_runs (pipeline_id, started_at);
    CREATE TABLE run_stages (
        run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        position INTEGER NOT NULL,
        stage TEXT NOT NULL,
        status TEXT NOT NULL,
        PRIMARY KEY (run_id, stage)
    );
    CREATE TABLE run_events (
        run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        sequence INTEGER NOT NULL,
        timestamp TEXT NOT NULL,
        kind TEXT NOT NULL,
        stage TEXT,
        status TEXT,
        level TEXT NOT NULL,
        message TEXT NOT NULL,
        simulation_only INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (run_id, sequence)
    );
    CREATE TABLE run_records (
        run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        step TEXT NOT NULL CHECK (step IN ('ingested', 'transformed')),
        position INTEGER NOT NULL,
        record_json TEXT NOT NULL,
        PRIMARY KEY (run_id, step, position)
    );
    CREATE TABLE quality_findings (
        run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        rule_id TEXT NOT NULL,
        rule_name TEXT NOT NULL,
        severity TEXT NOT NULL,
        message TEXT NOT NULL,
        affected_rows INTEGER NOT NULL,
        row_indexes_json TEXT NOT NULL,
        PRIMARY KEY (run_id, rule_id)
    );
    CREATE TABLE incidents (
        run_id TEXT PRIMARY KEY REFERENCES pipeline_runs (run_id),
        pipeline_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        summary TEXT NOT NULL,
        failed_rule_ids_json TEXT NOT NULL,
        opened_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS pipeline_output (
        run_id TEXT NOT NULL,
        pipeline_id TEXT NOT NULL,
        scenario_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        record_json TEXT NOT NULL,
        PRIMARY KEY (run_id, position)
    );
    CREATE TABLE tool_calls (
        call_id INTEGER PRIMARY KEY AUTOINCREMENT,
        called_at TEXT NOT NULL,
        agent TEXT NOT NULL,
        tool TEXT NOT NULL,
        arguments_json TEXT NOT NULL,
        run_id TEXT,
        outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'error', 'blocked')),
        detail TEXT NOT NULL DEFAULT '',
        duration_ms INTEGER NOT NULL
    );
    """,
    # 2: tools now come from two places; NULL is a call to a tool that is not in the catalog.
    """
    ALTER TABLE tool_calls ADD COLUMN source TEXT CHECK (source IN ('local', 'mcp'));
    """,
    # 3: approved data now lives only in the destination file (pipeline_runs.destination).
    """
    DROP TABLE IF EXISTS pipeline_output;
    """,
    # 4: stable incidents, correction attempts and agent investigation history.
    """
    CREATE TABLE incident_workflows (
        incident_id TEXT PRIMARY KEY REFERENCES pipeline_runs (run_id),
        latest_run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        status TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE incident_attempts (
        run_id TEXT PRIMARY KEY REFERENCES pipeline_runs (run_id),
        incident_id TEXT NOT NULL REFERENCES incident_workflows (incident_id),
        correction_reason TEXT
    );
    INSERT INTO incident_workflows
        SELECT run_id, run_id, 'awaiting_correction', opened_at FROM incidents;
    INSERT INTO incident_attempts
        SELECT run_id, run_id, NULL FROM incidents;
    CREATE TABLE agent_sessions (
        session_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        outcome_json TEXT,
        error TEXT
    );
    CREATE UNIQUE INDEX one_active_agent_session ON agent_sessions (run_id) WHERE status = 'running';
    CREATE TABLE agent_steps (
        step_id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES agent_sessions (session_id),
        timestamp TEXT NOT NULL,
        agent TEXT NOT NULL,
        kind TEXT NOT NULL,
        message TEXT NOT NULL
    );
    """,
    # 5: automatic actions of the remediation agent and the records held back by a quarantine.
    """
    CREATE TABLE incident_actions (
        action_id INTEGER PRIMARY KEY AUTOINCREMENT,
        incident_id TEXT NOT NULL REFERENCES incident_workflows (incident_id),
        source_run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        action TEXT NOT NULL CHECK (action IN ('retry_ingestion', 'quarantine_failed_records')),
        requested_by TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('running', 'executed', 'failed')),
        detail TEXT NOT NULL DEFAULT '',
        result_run_id TEXT REFERENCES pipeline_runs (run_id),
        requested_at TEXT NOT NULL,
        finished_at TEXT
    );
    -- The same action runs at most once on the same attempt (a failed one may be asked again).
    CREATE UNIQUE INDEX one_action_per_attempt ON incident_actions (source_run_id, action)
        WHERE status != 'failed';
    CREATE TABLE quarantined_records (
        source_run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        position INTEGER NOT NULL,
        action_id INTEGER NOT NULL REFERENCES incident_actions (action_id),
        rule_ids_json TEXT NOT NULL,
        record_json TEXT NOT NULL,
        PRIMARY KEY (source_run_id, position)
    );
    """,
    # 6: failed rows have their own store and an explicit lifecycle status.
    """
    ALTER TABLE quarantined_records RENAME TO failed_records;
    ALTER TABLE failed_records ADD COLUMN status TEXT NOT NULL DEFAULT 'held'
        CHECK (status IN ('held', 'released', 'discarded'));
    """,
    # 7: durable approvals, action recovery keys and evidence-linked memory.
    """
    ALTER TABLE incident_actions ADD COLUMN execution_run_id TEXT;
    ALTER TABLE incident_actions ADD COLUMN request_json TEXT NOT NULL DEFAULT '{}';
    CREATE UNIQUE INDEX action_execution_run ON incident_actions (execution_run_id)
        WHERE execution_run_id IS NOT NULL;
    CREATE TABLE failed_record_approvals (
        approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_run_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        target_status TEXT NOT NULL CHECK (target_status IN ('released', 'discarded')),
        reason TEXT NOT NULL,
        requested_by TEXT NOT NULL,
        decided_by TEXT,
        status TEXT NOT NULL CHECK (status IN ('pending', 'executed', 'rejected')),
        requested_at TEXT NOT NULL,
        finished_at TEXT,
        FOREIGN KEY (source_run_id, position) REFERENCES failed_records (source_run_id, position)
    );
    CREATE UNIQUE INDEX one_pending_record_approval
        ON failed_record_approvals (source_run_id, position) WHERE status = 'pending';
    CREATE TABLE incident_memories (
        memory_id INTEGER PRIMARY KEY AUTOINCREMENT,
        pipeline_id TEXT NOT NULL,
        content TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        valid_until TEXT NOT NULL
    );
    CREATE INDEX active_memory_by_pipeline
        ON incident_memories (pipeline_id, valid_until);
    CREATE UNIQUE INDEX unique_incident_memory
        ON incident_memories (pipeline_id, source_ref, content);
    """,
    # 8: explicit identity attestations and approvals for bounded rule-threshold changes.
    """
    ALTER TABLE failed_record_approvals ADD COLUMN requester_attested INTEGER NOT NULL DEFAULT 0
        CHECK (requester_attested IN (0, 1));
    ALTER TABLE failed_record_approvals ADD COLUMN decider_attested INTEGER NOT NULL DEFAULT 0
        CHECK (decider_attested IN (0, 1));
    CREATE TABLE pipeline_rule_approvals (
        approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
        incident_id TEXT NOT NULL REFERENCES incident_workflows (incident_id),
        pipeline_id TEXT NOT NULL,
        rule_id TEXT NOT NULL,
        attribute TEXT NOT NULL CHECK (attribute IN ('minimum_count', 'maximum_delay_minutes')),
        previous_value INTEGER NOT NULL,
        proposed_value INTEGER NOT NULL,
        reason TEXT NOT NULL,
        requested_by TEXT NOT NULL,
        requester_attested INTEGER NOT NULL CHECK (requester_attested IN (0, 1)),
        decided_by TEXT,
        decider_attested INTEGER NOT NULL DEFAULT 0 CHECK (decider_attested IN (0, 1)),
        status TEXT NOT NULL CHECK (status IN ('pending', 'executed', 'rejected')),
        requested_at TEXT NOT NULL,
        finished_at TEXT
    );
    CREATE UNIQUE INDEX one_pending_rule_change
        ON pipeline_rule_approvals (incident_id, rule_id, attribute) WHERE status = 'pending';
    CREATE TABLE pipeline_rule_overrides (
        pipeline_id TEXT NOT NULL,
        rule_id TEXT NOT NULL,
        attribute TEXT NOT NULL CHECK (attribute IN ('minimum_count', 'maximum_delay_minutes')),
        value INTEGER NOT NULL,
        approval_id INTEGER NOT NULL REFERENCES pipeline_rule_approvals (approval_id),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (pipeline_id, rule_id, attribute)
    );
    """,
    # 9: request-level model telemetry and durable evaluation reports.
    """
    CREATE TABLE model_calls (
        call_id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT REFERENCES agent_sessions (session_id),
        run_id TEXT NOT NULL REFERENCES pipeline_runs (run_id),
        agent TEXT NOT NULL,
        model_name TEXT NOT NULL,
        provider TEXT NOT NULL,
        started_at TEXT NOT NULL,
        duration_ms REAL NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'error')),
        input_tokens INTEGER,
        output_tokens INTEGER
    );
    CREATE INDEX model_calls_by_run ON model_calls (run_id, call_id);
    CREATE TABLE evaluation_reports (
        evaluation_id TEXT PRIMARY KEY,
        started_at TEXT NOT NULL,
        report_json TEXT NOT NULL
    );
    """,
    # 10: associate automatic actions with the logical investigation that requested them.
    """
    ALTER TABLE incident_actions ADD COLUMN session_id TEXT REFERENCES agent_sessions (session_id);
    ALTER TABLE agent_sessions ADD COLUMN active_since TEXT;
    CREATE INDEX actions_by_session ON incident_actions (session_id);
    """,
    # 11: keep invalidated memory and its provenance in the audit history.
    """
    ALTER TABLE incident_memories ADD COLUMN invalidated_at TEXT;
    ALTER TABLE incident_memories ADD COLUMN invalidated_by_type TEXT
        CHECK (invalidated_by_type IN ('agent', 'user'));
    ALTER TABLE incident_memories ADD COLUMN invalidated_by TEXT;
    ALTER TABLE incident_memories ADD COLUMN invalidation_reason TEXT;
    ALTER TABLE incident_memories ADD COLUMN invalidation_source_ref TEXT;
    ALTER TABLE incident_memories ADD COLUMN invalidation_run_id TEXT REFERENCES pipeline_runs (run_id);
    """,
    # 12: preserve the selected model across investigation continuations.
    """
    ALTER TABLE agent_sessions ADD COLUMN selected_model TEXT;
    """,
]


class Database:
    """The local control database (run history, logs, findings, incidents, tool audit).

    The schema is brought up to date when it is opened. Approved data is not stored here.
    """

    def __init__(self, path: str | Path = DEFAULT_DATABASE) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Open a connection, commit on success and roll back on error."""
        with closing(sqlite3.connect(self.path, timeout=10)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                yield connection

    @property
    def schema_version(self) -> int:
        with self.transaction() as connection:
            return connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]

    def clear(self) -> None:
        """Erase application data while preserving the migrated schema."""
        with self.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("PRAGMA defer_foreign_keys = ON")
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' AND name != 'schema_migrations'"
            ).fetchall()
            for table in tables:
                name = table["name"].replace('"', '""')
                connection.execute(f'DELETE FROM "{name}"')
            connection.execute("DELETE FROM sqlite_sequence")

    def _migrate(self) -> None:
        with closing(sqlite3.connect(self.path, timeout=10)) as connection:
            connection.isolation_level = None
            # WAL lets the UI and the MCP server read while a run is being written.
            connection.execute("PRAGMA journal_mode = WAL")
            # The write lock makes concurrent processes apply each migration only once.
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                applied = {row[0] for row in connection.execute("SELECT version FROM schema_migrations")}
                for version, script in enumerate(MIGRATIONS, start=1):
                    if version in applied:
                        continue
                    for statement in script.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations VALUES (?, ?)",
                        (version, datetime.now(timezone.utc).isoformat()),
                    )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
