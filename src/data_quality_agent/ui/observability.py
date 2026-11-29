"""Model usage, session reports and a filterable, exportable timeline."""

import json
from math import ceil
from typing import Literal

import streamlit as st

from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.persistence.models import ModelCall
from data_quality_agent.persistence.telemetry import TelemetryRepository
from data_quality_agent.service import PipelineService
from data_quality_agent.ui.view_model import RunGroup, format_duration, group_runs


def _tokens(calls: list[ModelCall], field: Literal["input_tokens", "output_tokens"]) -> str:
    known = [value for call in calls if (value := getattr(call, field)) is not None]
    if not known:
        return "N/A"
    total = f"{sum(known):,}"
    return total if len(known) == len(calls) else f"≥ {total}"


def _percentile(values: list[float], percentile: float) -> float | None:
    return sorted(values)[max(0, ceil(len(values) * percentile) - 1)] if values else None


def render_usage(calls: list[ModelCall], *, key: str) -> None:
    st.markdown("#### Model usage")
    st.caption(
        "Tokens reported by the model; prices and monetary costs are not shown. "
        "N/A = not measured. Totals marked ≥ are incomplete. "
        "Only requests recorded since telemetry was enabled are included. "
        "Request latency includes the full response, not just time to first token."
    )
    cards = st.columns(4)
    cards[0].metric("Input tokens", _tokens(calls, "input_tokens"))
    cards[1].metric("Output tokens", _tokens(calls, "output_tokens"))
    cards[2].metric("Model requests", len(calls))
    cards[3].metric("Failed requests", sum(call.outcome == "error" for call in calls))
    if not calls:
        st.info("No model telemetry is available for this scope. Tokens cannot be recovered for older runs.")
        return
    latencies = [call.duration_ms / 1000 for call in calls]
    left, right = st.columns(2)
    left.metric("p50 latency", format_duration(_percentile(latencies, .5)))
    right.metric("p95 latency", format_duration(_percentile(latencies, .95)))
    by_model = []
    for model in sorted({call.model_name for call in calls}):
        selected = [call for call in calls if call.model_name == model]
        by_model.append({
            "Model": model, "Requests": len(selected),
            "Input tokens": _tokens(selected, "input_tokens"),
            "Output tokens": _tokens(selected, "output_tokens"),
            "Errors": sum(call.outcome == "error" for call in selected),
        })
    st.dataframe(by_model, hide_index=True, width="stretch")
    with st.expander("Details for each model request"):
        st.dataframe([
            {
                "Date (UTC)": call.started_at.isoformat(), "Agent": call.agent,
                "Model": call.model_name, "Provider": call.provider, "Status": call.outcome,
                "Input tokens": call.input_tokens, "Output tokens": call.output_tokens,
                "Latency (ms)": round(call.duration_ms, 2), "Run": call.run_id,
                "Investigation": call.session_id,
            }
            for call in calls
        ], hide_index=True, width="stretch")
        st.download_button(
            "Export telemetry", json.dumps([call.model_dump(mode="json") for call in calls], indent=2),
            file_name="model-calls.json", mime="application/json", key=f"usage_download_{key}",
        )


def incident_run_ids(service: PipelineService, run_id: str) -> list[str]:
    incident = service.incidents.get_for_run(run_id)
    if incident is None:
        return [run_id]
    return [attempt.run_id for attempt in service.incidents.list_attempts(incident.incident_id)]


def render_agents(service: PipelineService, run_ids: list[str], *, key: str) -> None:
    calls = TelemetryRepository(service.database).list_calls(run_ids=run_ids)
    render_usage(calls, key=key)
    sessions = [
        session for run_id in run_ids for session in service.incidents.list_sessions(run_id)
    ]
    if not sessions:
        st.info(
            "No investigation has started for this attempt. A continuation may belong "
            "to the investigation started for the main run."
        )
        return
    measured = {call.session_id for call in calls}
    if any(session.session_id not in measured for session in sessions):
        st.caption("Some investigations have no measurements: they predate telemetry or were interrupted before the first request.")
    for session in reversed(sessions):
        duration = (
            format_duration((session.finished_at - session.started_at).total_seconds())
            if session.finished_at is not None else "in progress"
        )
        with st.expander(f"Investigation · {session.status} · {duration} · {session.run_id[:8]}"):
            st.caption(f"Investigation `{session.session_id}` · run `{session.run_id}`")
            if session.error:
                st.error(session.error)
            if session.outcome:
                st.markdown("**Orchestrator summary**")
                st.write(session.outcome["summary"])
                st.json(session.outcome, expanded=False)
            for step in service.incidents.list_steps(session.session_id):
                with st.expander(f"{step.agent} · {step.kind} · {step.timestamp:%H:%M:%S}"):
                    st.code(step.message, language=None)


def render_logs(service: PipelineService, run_ids: list[str], *, key: str) -> None:
    rows = []
    for run_id in run_ids:
        for event in service.runs.get_events(run_id):
            rows.append({
                "Date (UTC)": event.timestamp.isoformat(), "Source": "Pipeline",
                "Level": event.level.value.upper(), "Actor": event.stage.value if event.stage else "pipeline",
                "Message": event.message, "Run": run_id, "Details": event.kind.value,
                "Simulation only": event.simulation_only,
            })
        for session in service.incidents.list_sessions(run_id):
            for step in service.incidents.list_steps(session.session_id):
                rows.append({
                    "Date (UTC)": step.timestamp.isoformat(), "Source": "Agents",
                    "Level": "ERROR" if step.kind == "error" else "INFO", "Actor": step.agent,
                    "Message": step.message, "Run": run_id, "Details": step.kind,
                    "Simulation only": False,
                })
    tools = AuditRepository(service.database).list_calls(run_ids=run_ids, limit=None)
    for call in tools:
        rows.append({
            "Date (UTC)": call.called_at.isoformat(), "Source": "Tools",
            "Level": "INFO" if call.outcome == "ok" else "WARNING" if call.outcome == "blocked" else "ERROR",
            "Actor": call.agent, "Message": f"{call.tool} · {call.outcome} · {call.detail}",
            "Run": call.run_id,
            "Simulation only": False,
            "Details": json.dumps({
                "tool_ref": f"tool:{call.call_id}", "source": call.source, "arguments": call.arguments,
                "duration_ms": call.duration_ms,
            }, ensure_ascii=False),
        })
    st.markdown("#### Timeline and audit")
    sources, levels, search = st.columns([1, 1, 2])
    source = sources.selectbox("Source", ["All", "Pipeline", "Agents", "Tools"], key=f"log_source_{key}")
    level = levels.selectbox("Level", ["All", "INFO", "WARNING", "ERROR", "DEBUG"], key=f"log_level_{key}")
    query = search.text_input("Search logs", key=f"log_query_{key}").casefold()
    filtered = sorted((
        row for row in rows
        if (source == "All" or row["Source"] == source)
        and (level == "All" or row["Level"] == level)
        and (not query or query in json.dumps(row, ensure_ascii=False).casefold())
    ), key=lambda row: row["Date (UTC)"])
    st.caption(f"{len(filtered)} of {len(rows)} events · selected history is not truncated")
    if filtered:
        st.dataframe(filtered, hide_index=True, width="stretch")
        with st.expander("Inspect full event"):
            index = st.selectbox(
                "Event", range(len(filtered)), key=f"log_detail_{key}",
                format_func=lambda value: (
                    f"{filtered[value]['Date (UTC)']} · {filtered[value]['Actor']} · "
                    f"{filtered[value]['Message'][:70]}"
                ),
            )
            st.code(filtered[index]["Message"], language=None)
            st.json(filtered[index], expanded=False)
        st.download_button(
            "Download filtered logs", json.dumps(filtered, indent=2, ensure_ascii=False),
            file_name="logs.json", mime="application/json", key=f"logs_download_{key}",
        )
    else:
        st.info("No events match these filters.")
    if tools:
        latency = _percentile([call.duration_ms / 1000 for call in tools], .95)
        left, middle, right = st.columns(3)
        left.metric("Tool calls", len(tools))
        middle.metric("Blocked tool calls", sum(call.outcome == "blocked" for call in tools))
        right.metric("Tool p95 latency", format_duration(latency))


def render_group_agents(service: PipelineService, group: RunGroup, *, key: str) -> None:
    render_agents(service, [group.primary.run_id], key=key)
    for index, summary in enumerate(group.secondary, start=1):
        with st.expander(f"Agents and tokens · Automatic attempt {index}"):
            st.caption(f"Technical ID: `{summary.run_id}`")
            render_agents(service, [summary.run_id], key=f"{key}_attempt_{summary.run_id}")


def render_group_logs(service: PipelineService, group: RunGroup, *, key: str) -> None:
    if group.secondary:
        st.caption(
            "Logs for the main run. Automatic attempts are shown in the sections below; "
            "steps from shared investigations remain associated with the run where they were recorded."
        )
    render_logs(service, [group.primary.run_id], key=key)
    for index, summary in enumerate(group.secondary, start=1):
        with st.expander(f"Logs and audit · Automatic attempt {index}"):
            st.caption(f"Technical ID: `{summary.run_id}`")
            render_logs(service, [summary.run_id], key=f"{key}_attempt_{summary.run_id}")


def render_observability(service: PipelineService) -> None:
    st.header("Observability")
    st.caption("Telemetry for runs in this control database. Evaluations have metrics and logs in their own workspace.")
    calls = TelemetryRepository(service.database).list_calls()
    models = sorted({call.model_name for call in calls})
    selected = st.multiselect("Models", models, default=models, key="metrics_models")
    render_usage([call for call in calls if call.model_name in selected], key="global")
    groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
    if groups:
        by_id = {group.primary.run_id: group for group in groups}
        roots = {run_id: group.primary.run_id for group in groups for run_id in group.run_ids}
        if "global_log_runs" in st.session_state:
            st.session_state["global_log_runs"] = list(dict.fromkeys(
                roots[run_id] for run_id in st.session_state["global_log_runs"] if run_id in roots
            ))
        selected_runs = st.multiselect(
            "Runs to inspect", options=list(by_id),
            format_func=lambda value: (
                f"{by_id[value].primary.scenario_id} · {by_id[value].status} · {value[:8]}"
            ),
            key="global_log_runs",
        )
        for run_id in selected_runs:
            with st.expander(f"Main run logs · {run_id[:8]}", expanded=True):
                render_group_logs(service, by_id[run_id], key=f"global_{run_id}")
