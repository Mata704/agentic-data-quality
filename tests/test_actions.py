import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from data_quality_agent.harness.policies import PolicyDenied, check_retry, source_status_freshness
from data_quality_agent.persistence.database import Database, MIGRATIONS
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR


def test_migration_moves_legacy_quarantine_rows_to_failed_records(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    Database(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO failed_records "
            "(source_run_id, position, action_id, rule_ids_json, record_json) VALUES (?, ?, ?, ?, ?)",
            ("old-run", 3, 1, '["valid-amount"]', '{"id":"failed"}'),
        )
        connection.execute("ALTER TABLE failed_records RENAME TO quarantined_records")
        connection.execute("ALTER TABLE quarantined_records DROP COLUMN status")
        connection.execute("DELETE FROM schema_migrations WHERE version = 6")

    migrated = Database(path)
    with migrated.transaction() as connection:
        row = connection.execute("SELECT * FROM failed_records").fetchone()
        old_table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'quarantined_records'"
        ).fetchone()
    assert migrated.schema_version == len(MIGRATIONS)
    assert row["source_run_id"] == "old-run"
    assert row["record_json"] == '{"id":"failed"}'
    assert row["status"] == "held"
    assert old_table is None


def investigating(service: PipelineService, scenario: str) -> str:
    run = service.run(SCENARIOS_DIR / scenario)
    service.incidents.start_session("session", run.run_id)
    return run.run_id


def test_execution_run_ids_are_unique_across_independent_control_databases(tmp_path: Path) -> None:
    first = PipelineService(tmp_path / "first.sqlite3")
    second = PipelineService(tmp_path / "second.sqlite3")
    first_run = first.run(SCENARIOS_DIR / "source_unavailable.json")
    second_run = second.run(SCENARIOS_DIR / "source_unavailable.json")
    first_action = first.actions.claim(
        first_run.run_id, first_run.run_id, "retry_ingestion", "test",
    )
    second_action = second.actions.claim(
        second_run.run_id, second_run.run_id, "retry_ingestion", "test",
    )

    first_execution = first.actions.execution_run_id(first_action)
    second_execution = second.actions.execution_run_id(second_action)
    assert first_execution != second_execution

    with first.database.transaction() as connection:
        connection.execute(
            "UPDATE incident_actions SET execution_run_id = NULL WHERE action_id = ?",
            (first_action,),
        )
    assert first.actions.ensure_execution_run_id(first_action) == first_execution


def test_retry_runs_only_when_the_source_is_available_and_once_per_attempt(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "source_unavailable.json")
    fresh_snapshot = datetime.now(timezone.utc).isoformat()
    with pytest.raises(PolicyDenied, match="investigation"):
        service.retry_ingestion(
            run.run_id, requested_by="test", source_status="operational",
            source_status_as_of=fresh_snapshot,
        )

    service.incidents.start_session("session", run.run_id)
    with pytest.raises(PolicyDenied, match="'down'"):
        service.retry_ingestion(
            run.run_id, requested_by="test", source_status="down",
            source_status_as_of=fresh_snapshot,
        )
    with pytest.raises(PolicyDenied, match="older than 24 hours"):
        service.retry_ingestion(
            run.run_id, requested_by="test", source_status="operational",
            source_status_as_of=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
        )
    result = service.retry_ingestion(
        run.run_id, requested_by="test", source_status="operational",
        source_status_as_of=fresh_snapshot,
    )
    assert (result["status"], result["pipeline_status"], result["records_delivered"]) == ("executed", "succeeded", 40)
    assert "records" not in result
    with pytest.raises(PolicyDenied, match="latest attempt"):
        service.retry_ingestion(
            run.run_id, requested_by="test", source_status="operational",
            source_status_as_of=fresh_snapshot,
        )


def test_retry_budget_and_kind_come_from_the_pipeline_policy(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run_id = investigating(service, "source_unavailable.json")
    run = service.runs.get_run(run_id)
    pipeline = service.action_service._stored_pipeline(run_id)
    assert run is not None and pipeline is not None
    fresh_snapshot = datetime.now(timezone.utc).isoformat()
    with pytest.raises(PolicyDenied, match="2 automatic retries"):
        check_retry(incident_kind="pipeline_failure", run=run, pipeline=pipeline, retries_done=2,
                    source_status="operational", source_status_as_of=fresh_snapshot)
    with pytest.raises(PolicyDenied, match="failed pipeline run"):
        check_retry(incident_kind="data_quality", run=run, pipeline=pipeline, retries_done=0,
                    source_status="operational", source_status_as_of=fresh_snapshot)


def test_source_status_freshness_rejects_missing_future_and_old_snapshots() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

    assert source_status_freshness("2026-11-28T11:00:00+00:00", now=now)["fresh"] is True
    assert source_status_freshness("2026-11-15T06:00:00+00:00", now=now)["fresh"] is False
    assert source_status_freshness("2026-11-29T12:00:00+00:00", now=now)["fresh"] is False
    assert source_status_freshness(None, now=now)["fresh"] is False


def test_quarantine_cannot_fix_batch_level_rules(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run_id = investigating(service, "late_and_low_volume.json")
    with pytest.raises(PolicyDenied, match="whole batch"):
        service.quarantine_failed_records(run_id, requested_by="test")
    assert service.actions.list_actions(run_id) == []


def test_quarantine_rejects_conflicting_duplicate_keys(tmp_path: Path) -> None:
    from data_quality_agent.simulator.engine import load_pipeline, load_scenario
    from data_quality_agent.simulator.input_data import load_records

    service = PipelineService(tmp_path / "history.sqlite3")
    scenario = load_scenario(SCENARIOS_DIR / "healthy.json")
    records = load_records(load_pipeline(scenario.pipeline_id), scenario.seed, None)
    conflicting_copy = dict(records[0])
    conflicting_copy["amount"] = conflicting_copy["amount"] + 1
    records.append(conflicting_copy)
    run = service.run(scenario, input_records=records)
    service.incidents.start_session("session", run.run_id)

    with pytest.raises(PolicyDenied, match="conflicting records"):
        service.quarantine_failed_records(run.run_id, requested_by="test")

    assert service.actions.list_actions(run.run_id) == []


def test_the_same_action_runs_once_on_an_attempt(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run_id = investigating(service, "few_invalid_records.json")
    service.actions.claim(run_id, run_id, "quarantine_failed_records", "test")
    with pytest.raises(PolicyDenied, match="already executed"):
        service.quarantine_failed_records(run_id, requested_by="test")


def test_failed_record_disposition_requires_distinct_human_approval(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run_id = investigating(service, "few_invalid_records.json")
    service.quarantine_failed_records(run_id, requested_by="test")
    [record] = service.actions.list_failed_records(run_id)[:1]
    approval_id = service.approvals.request(
        source_run_id=record.source_run_id, position=record.position, target_status="discarded",
        reason="Reviewed and deemed unusable.", requested_by="analyst", identity_attested=True,
    )
    with pytest.raises(PolicyDenied, match="different person"):
        service.approvals.approve(approval_id, decided_by="analyst", identity_attested=True)
    with pytest.raises(PolicyDenied, match="Confirm"):
        service.approvals.approve(approval_id, decided_by="reviewer", identity_attested=False)
    approved = service.approvals.approve(approval_id, decided_by="reviewer", identity_attested=True)
    assert (approved.status, approved.decided_by) == ("executed", "reviewer")
    updated = service.actions.list_failed_records(run_id)[0]
    assert updated.status == "discarded"

    second = service.actions.list_failed_records(run_id)[1]
    stale_approval = service.approvals.request(
        source_run_id=second.source_run_id, position=second.position, target_status="released",
        reason="Review the row.", requested_by="analyst", identity_attested=True,
    )
    with service.database.transaction() as connection:
        connection.execute(
            "UPDATE failed_records SET status = 'discarded' "
            "WHERE source_run_id = ? AND position = ?",
            (second.source_run_id, second.position),
        )
    with pytest.raises(PolicyDenied, match="Only a held"):
        service.approvals.approve(stale_approval, decided_by="reviewer", identity_attested=True)


def test_interrupted_action_recovery_reuses_the_same_run_and_delivery(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    source = service.run(SCENARIOS_DIR / "source_unavailable.json")
    source_id = source.run_id
    service.incidents.start_session("interrupted", source_id)
    action_id = service.actions.claim(
        source_id, source_id, "retry_ingestion", "remediation",
        request={
            "source_status": "operational",
            "source_status_as_of": datetime.now(timezone.utc).isoformat(),
        },
    )
    with pytest.raises(PolicyDenied, match="still active"):
        service.recover_interrupted_actions(source_id)
    execution_id = service.actions.execution_run_id(action_id)
    pipeline = service.action_service._stored_pipeline(source_id)
    scenario = service.action_service._bundled_scenario(source.scenario_id).model_copy(update={"faults": []})
    result = service._run(
        scenario, pipeline, incident_id=source_id, reason="Interrupted action simulation.",
        destination_path=source.destination, run_id=execution_id,
    )
    with service.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_sessions SET active_since = '2000-01-01T00:00:00+00:00' "
            "WHERE session_id = 'interrupted'",
        )
        connection.execute(
            "UPDATE pipeline_runs SET status = 'running', finished_at = NULL WHERE run_id = ?",
            (execution_id,),
        )
    assert len(service.runs.get_output(execution_id)) == 40

    [recovered] = service.recover_interrupted_actions(source_id)

    assert recovered["run_id"] == result.run_id == execution_id
    assert len(service.runs.get_output(execution_id)) == 40
    [action] = service.actions.list_actions(source_id)
    assert (action.status, action.result_run_id) == ("executed", execution_id)
