import asyncio
import re
import sqlite3
from pathlib import Path

import pytest

from data_quality_agent.harness.policies import PolicyDenied
from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.persistence.database import Database, MIGRATIONS
from data_quality_agent.persistence.memory import MemoryRepository
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR
from data_quality_agent.tools.data_tools import DataQualityTools
from data_quality_agent.tools.gateway import ToolGateway


def test_migration_preserves_existing_memories(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        for version, migration in enumerate(MIGRATIONS[:10], start=1):
            connection.executescript(migration)
            connection.execute("INSERT INTO schema_migrations VALUES (?, '2000-01-01')", (version,))
        connection.execute(
            "INSERT INTO incident_memories "
            "(pipeline_id, content, source_ref, created_by, created_at, valid_until) VALUES (?, ?, ?, ?, ?, ?)",
            ("orders_daily", "Old note", "tool:1", "investigation",
             "2020-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"),
        )
    repository = MemoryRepository(Database(path))
    [note] = repository.active_for_pipeline("orders_daily")
    assert note.content == "Old note"
    assert note.invalidated_at is None


def test_memory_requires_successful_same_incident_evidence_and_expires(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    call_id = AuditRepository(service.database).record(
        agent="diagnosis", tool="get_run_summary", source="local", arguments={},
        run_id=run.run_id, outcome="ok", detail="", duration_ms=1,
    )
    memory = MemoryRepository(service.database)

    saved = memory.add(
        run_id=run.run_id, content="Orders source has had repeated status normalization failures.",
        source_ref=f"tool:{call_id}", created_by="diagnosis", valid_days=30,
    )
    assert memory.active_for_pipeline(run.pipeline_id) == [saved]
    assert DataQualityTools(service.runs).get_relevant_memory(run.run_id)["memories"] == [
        {
            "ref": f"memory:{saved.memory_id}",
            "content": saved.content,
            "source_ref": saved.source_ref,
            "created_at": saved.created_at.isoformat(),
            "valid_until": saved.valid_until.isoformat(),
        }
    ]
    with pytest.raises(PolicyDenied, match="successful tool result"):
        memory.add(
            run_id=run.run_id, content="Unsupported claim.", source_ref="tool:99999",
            created_by="diagnosis", valid_days=30,
        )
    with pytest.raises(PolicyDenied, match="personal data"):
        memory.add(
            run_id=run.run_id, content="Contact user@example.com for confirmation.",
            source_ref=f"tool:{call_id}", created_by="diagnosis", valid_days=30,
        )
    with service.database.transaction() as connection:
        connection.execute(
            "UPDATE incident_memories SET valid_until = '2000-01-01T00:00:00+00:00' "
            "WHERE memory_id = ?", (saved.memory_id,),
        )
    assert memory.active_for_pipeline(run.pipeline_id) == []


def test_manual_invalidation_preserves_audit_and_prevents_reuse(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    evidence = AuditRepository(service.database).record(
        agent="investigation", tool="get_run_summary", source="local", arguments={},
        run_id=run.run_id, outcome="ok", detail="", duration_ms=1,
    )
    repository = MemoryRepository(service.database)
    saved = repository.add(
        run_id=run.run_id, content="The source is unavailable.", source_ref=f"tool:{evidence}",
        created_by="investigation", valid_days=30,
    )
    with pytest.raises(ValueError, match="reason"):
        repository.invalidate_by_user(saved.memory_id, pipeline_id=run.pipeline_id, reason=" ", invalidated_by="Ana")
    with pytest.raises(PolicyDenied, match="pipeline"):
        repository.invalidate_by_user(saved.memory_id, pipeline_id="other", reason="Wrong", invalidated_by="Ana")
    invalidated = repository.invalidate_by_user(
        saved.memory_id, pipeline_id=run.pipeline_id, reason="The source was available.", invalidated_by="Ana",
    )
    assert invalidated.invalidated_at is not None
    assert (invalidated.invalidated_by_type, invalidated.invalidated_by, invalidated.invalidation_reason) == (
        "user", "Ana", "The source was available.",
    )
    assert repository.active_for_pipeline(run.pipeline_id) == []
    assert repository.list_for_pipeline(run.pipeline_id) == [invalidated]
    with pytest.raises(PolicyDenied, match="already invalidated"):
        repository.invalidate_by_user(saved.memory_id, pipeline_id=run.pipeline_id, reason="Again", invalidated_by="Ana")
    with pytest.raises(PolicyDenied, match="invalidated"):
        repository.add(
            run_id=run.run_id, content=saved.content, source_ref=saved.source_ref,
            created_by="investigation", valid_days=30,
        )


def test_agent_invalidation_requires_current_evidence_and_is_audited(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    other_run = service.run(SCENARIOS_DIR / "source_unavailable.json")
    audit = AuditRepository(service.database)
    evidence = audit.record(
        agent="investigation", tool="get_run_summary", source="local", arguments={},
        run_id=run.run_id, outcome="ok", detail="", duration_ms=1,
    )
    repository = MemoryRepository(service.database)
    other_evidence = audit.record(
        agent="investigation", tool="get_run_summary", source="local", arguments={},
        run_id=other_run.run_id, outcome="ok", detail="", duration_ms=1,
    )
    note = repository.add(
        run_id=run.run_id, content="The source is unavailable.", source_ref=f"tool:{evidence}",
        created_by="investigation", valid_days=30,
    )

    async def exercise() -> None:
        gw = ToolGateway(DataQualityTools(service.runs, author="investigation"), audit, "investigation", run_id=run.run_id)
        memory = await gw.call("get_relevant_memory", {"run_id": run.run_id})
        args = {
            "run_id": run.run_id, "memory_id": note.memory_id,
            "reason": "The current findings contradict this note.", "source_ref": memory["tool_ref"],
        }
        denied = await gw.call("invalidate_incident_memory", args)
        assert denied["status"] == "blocked"
        args["source_ref"] = f"tool:{other_evidence}"
        assert (await gw.call("invalidate_incident_memory", args))["status"] == "blocked"
        facts = await gw.call("get_run_summary", {"run_id": run.run_id})
        args["source_ref"] = facts["tool_ref"]
        args["reason"] = " "
        assert "reason" in (await gw.call("invalidate_incident_memory", args))["error"]
        args["reason"] = "The current findings contradict this note."
        result = await gw.call("invalidate_incident_memory", args)
        assert result["status"] == "invalidated"
        assert (await gw.call("get_relevant_memory", {"run_id": run.run_id}))["memories"] == []
        other = ToolGateway(DataQualityTools(service.runs, author="remediation"), audit, "remediation", run_id=run.run_id)
        assert (await other.call("invalidate_incident_memory", args))["status"] == "blocked"
        saved = repository.get(note.memory_id)
        assert saved.invalidated_by_type == "agent"
        assert saved.invalidated_by == "investigation"
        assert saved.invalidation_source_ref == facts["tool_ref"]

    asyncio.run(exercise())
    calls = [call for call in audit.list_calls(run_id=run.run_id) if call.tool == "invalidate_incident_memory"]
    assert {call.outcome for call in calls} == {"ok", "blocked", "error"}


def test_agent_cannot_invalidate_an_expired_memory_but_user_can(tmp_path: Path) -> None:
    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    evidence = AuditRepository(service.database).record(
        agent="investigation", tool="get_run_summary", source="local", arguments={},
        run_id=run.run_id, outcome="ok", detail="", duration_ms=1,
    )
    repository = MemoryRepository(service.database)
    note = repository.add(
        run_id=run.run_id, content="An old note.", source_ref=f"tool:{evidence}",
        created_by="investigation", valid_days=1,
    )
    with service.database.transaction() as connection:
        connection.execute(
            "UPDATE incident_memories SET valid_until = '2000-01-01T00:00:00+00:00' WHERE memory_id = ?",
            (note.memory_id,),
        )
    with pytest.raises(PolicyDenied, match="only invalidate active"):
        repository.invalidate_by_agent(
            note.memory_id, run_id=run.run_id, reason="Wrong", source_ref=f"tool:{evidence}",
            invalidated_by="investigation",
        )
    invalidated = repository.invalidate_by_user(
        note.memory_id, pipeline_id=run.pipeline_id, reason="Wrong", invalidated_by="Ana",
    )
    assert invalidated.invalidated_by_type == "user"


def test_investigation_agent_can_invalidate_a_memory_in_its_normal_flow(tmp_path: Path) -> None:
    from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel
    from test_agents import content, scripted_model

    service = PipelineService(tmp_path / "history.sqlite3")
    previous = service.run(SCENARIOS_DIR / "quality_issues.json")
    audit = AuditRepository(service.database)
    evidence = audit.record(
        agent="investigation", tool="get_run_summary", source="local", arguments={},
        run_id=previous.run_id, outcome="ok", detail="", duration_ms=1,
    )
    repository = MemoryRepository(service.database)
    note = repository.add(
        run_id=previous.run_id, content="The source is unavailable.", source_ref=f"tool:{evidence}",
        created_by="investigation", valid_days=30,
    )
    base = scripted_model()

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        names = {tool.name for tool in info.function_tools}
        if "invalidate_incident_memory" in names:
            prompt = next(
                part.content for message in messages if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, UserPromptPart)
            )
            assert isinstance(prompt, str)
            assert note.content in prompt
            assert f"memory:{note.memory_id}" in prompt
            assert "get_relevant_memory" not in names
            assert "remember_incident_context" not in names
            returned = {
                part.tool_name: content(part.content)
                for message in messages if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, ToolReturnPart) and part.tool_name in names
            }
            match = re.search(r"Current attempt run_id: ([\w-]+)", prompt)
            assert match
            run_id = match.group(1)
            if "get_run_summary" not in returned:
                return ModelResponse(parts=[ToolCallPart("get_run_summary", {"run_id": run_id})])
            if "invalidate_incident_memory" not in returned:
                return ModelResponse(parts=[ToolCallPart("invalidate_incident_memory", {
                    "run_id": run_id, "memory_id": note.memory_id,
                    "reason": "The current findings contradict this note.",
                    "source_ref": returned["get_run_summary"]["tool_ref"],
                })])
        assert base.function is not None
        return base.function(messages, info)

    current = service.run(SCENARIOS_DIR / "quality_issues.json", agent_model=FunctionModel(respond))
    invalidated = repository.get(note.memory_id)
    assert invalidated.invalidated_by_type == "agent"
    assert invalidated.invalidation_run_id == current.run_id
    calls = audit.list_calls(run_id=current.run_id)
    assert any(call.tool == "get_relevant_memory" and call.outcome == "ok" for call in calls)
    assert any(call.tool == "remember_incident_context" and call.outcome == "ok" for call in calls)
    assert any(call.tool == "invalidate_incident_memory" and call.outcome == "ok" for call in calls)
    active_memories = repository.active_for_pipeline(current.pipeline_id)
    assert all(memory.memory_id != note.memory_id for memory in active_memories)
    assert any(memory.source_ref.startswith("tool:") for memory in active_memories)


def test_automatic_persistence_does_not_restore_an_invalidated_note(tmp_path: Path) -> None:
    from data_quality_agent.harness.specialists import InvestigationReport, Observed
    from data_quality_agent.harness.team import AgentTeam
    from test_agents import scripted_model

    service = PipelineService(tmp_path / "history.sqlite3")
    previous = service.run(SCENARIOS_DIR / "quality_issues.json")
    current = service.run(SCENARIOS_DIR / "quality_issues.json")
    audit = AuditRepository(service.database)
    previous_evidence = audit.record(
        agent="investigation", tool="get_run_summary", source="local", arguments={},
        run_id=previous.run_id, outcome="ok", detail="", duration_ms=1,
    )
    current_evidence = audit.record(
        agent="investigation", tool="get_run_summary", source="local", arguments={},
        run_id=current.run_id, outcome="ok", detail="", duration_ms=1,
    )
    content = "Previous unknown incident finding: Repeat finding."
    repository = MemoryRepository(service.database)
    note = repository.add(
        run_id=previous.run_id, content=content, source_ref=f"tool:{previous_evidence}",
        created_by="investigation", valid_days=30,
    )
    repository.invalidate_by_user(
        note.memory_id, pipeline_id=current.pipeline_id, reason="This note is no longer useful.",
        invalidated_by="tester",
    )
    steps: list[tuple[str, str, str]] = []
    team = AgentTeam(
        scripted_model(), service.runs, None, current.run_id,
        lambda agent, kind, message: steps.append((agent, kind, message)),
    )
    ref = f"tool:{current_evidence}"
    team.attempt_reports.append(InvestigationReport(
        role="investigation",
        summary="Repeat finding.",
        evidence_refs=[ref],
        recommendation="Verify against current evidence.",
        cause_code="unknown",
        decision="complete",
    ))
    team.attempt_observed = Observed(
        refs={ref},
        ref_tools={ref: "get_run_summary"},
    )

    asyncio.run(team._persist_incident_memory())

    assert repository.active_for_pipeline(current.pipeline_id) == []
    assert any("this note was invalidated" in message for _, _, message in steps)
    assert not any(
        call.tool == "remember_incident_context"
        for call in audit.list_calls(run_id=current.run_id)
    )


def test_long_investigation_summary_is_saved_from_compact_run_facts(tmp_path: Path) -> None:
    from data_quality_agent.harness.specialists import InvestigationReport, Observed
    from data_quality_agent.harness.team import AgentTeam
    from test_agents import scripted_model

    service = PipelineService(tmp_path / "history.sqlite3")
    run = service.run(SCENARIOS_DIR / "quality_issues.json")
    audit = AuditRepository(service.database)
    evidence = audit.record(
        agent="investigation", tool="get_quality_findings", source="local", arguments={},
        run_id=run.run_id, outcome="ok", detail="", duration_ms=1,
    )
    ref = f"tool:{evidence}"
    repository = MemoryRepository(service.database)
    team = AgentTeam(scripted_model(), service.runs, None, run.run_id, lambda *_: None)
    team.attempt_reports.append(InvestigationReport(
        role="investigation",
        summary="Long report summary. " * 40,
        evidence_refs=[ref],
        recommendation="Review the current batch.",
        cause_code="freshness_or_volume",
        decision="complete",
    ))
    team.attempt_observed = Observed(
        refs={ref},
        ref_tools={ref: "get_quality_findings"},
        tool_results={
            "get_quality_findings": {
                "failed": [{"rule_id": "minimum-volume"}, {"rule_id": "freshness"}],
            },
        },
    )

    asyncio.run(team._persist_incident_memory())

    [memory] = repository.active_for_pipeline(run.pipeline_id)
    assert len(memory.content) <= 500
    assert "freshness_or_volume" in memory.content
    assert "minimum-volume" in memory.content
    assert "freshness" in memory.content
    assert memory.source_ref == ref
    assert any(
        call.tool == "remember_incident_context" and call.outcome == "ok"
        for call in audit.list_calls(run_id=run.run_id)
    )
