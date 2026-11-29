"""Presentation of pipeline progress, history and results."""

from __future__ import annotations

import html
import json
from typing import TYPE_CHECKING, Any

import streamlit as st

from data_quality_agent.harness.model import SUGGESTED_MODELS
from data_quality_agent.persistence.models import AgentStep, IncidentAction, IncidentWorkflow, RunSummary
from data_quality_agent.simulator.models import PipelineRun, StageName
from data_quality_agent.ui.view_model import (
    RUN_BADGES,
    STEP_STATE_LABELS,
    RunTracker,
    RunGroup,
    StepView,
    StepState,
    format_duration,
    format_log_line,
    run_metrics,
    group_runs,
)

if TYPE_CHECKING:
    from data_quality_agent.service import PipelineService

SELECTED_KEY = "selected_run"
NEXT_SELECTION_KEY = "next_selected_run"
_HISTORY_BADGES = {status.value: label for status, label in RUN_BADGES.items()}
_HISTORY_BADGES["running"] = "🟡 Em execução"
_EXPANDED_STATES = {StepState.RUNNING, StepState.FAILED, StepState.WAITING}
_GRAPH_COLORS = {
    StepState.QUEUED: "#8794a7",
    StepState.RUNNING: "#d97706",
    StepState.SUCCEEDED: "#0f9f78",
    StepState.FAILED: "#dc4c64",
    StepState.SKIPPED: "#8794a7",
    StepState.WAITING: "#b7791f",
}


def select_model(*, key: str, require_choice: bool = False, disabled: bool = False) -> str:
    selected = st.selectbox(
        "Modelo OpenAI", [*SUGGESTED_MODELS, "Outro"],
        index=None if require_choice else 0, key=f"{key}_model", disabled=disabled,
    )
    if selected == "Outro":
        return st.text_input("Identificador do modelo", key=f"{key}_custom_model", disabled=disabled)
    return selected or ""


def apply_theme() -> None:
    st.markdown(
        """<style>
        .block-container { max-width: 1600px; padding-top: 1.8rem; }
        h1, h2, h3 { letter-spacing: -0.035em; }
        [data-testid="stSidebar"] {
            border-right: 1px solid color-mix(in srgb, currentColor 10%, transparent);
        }
        [data-testid="stSidebar"] [role="radiogroup"] label {
            border-radius: 10px; padding: .35rem .55rem;
        }
        [data-testid="stSidebar"] [role="radiogroup"] label:hover {
            background: color-mix(in srgb, #0d9488 10%, transparent);
        }
        [data-testid="stMetric"] {
            border: 1px solid color-mix(in srgb, currentColor 10%, transparent);
            border-radius: 14px; padding: 12px 14px;
            background: color-mix(in srgb, var(--secondary-background-color) 70%, transparent);
        }
        [data-testid="stMetricValue"] {
            font-variant-numeric: tabular-nums; font-size: 1.45rem; line-height: 1.3;
        }
        [data-testid="stMetricLabel"] p { font-size: .8rem; }
        [data-baseweb="tab-list"] { gap: .5rem; border-bottom: 1px solid #8794a733; }
        [data-baseweb="tab"] { padding: .75rem .8rem; font-weight: 600; }
        div[data-testid="stExpander"], div[data-testid="stVerticalBlockBorderWrapper"] {
            border-radius: 14px;
        }
        .studio-label { color: #0d9488; font-weight: 800; font-size: .75rem;
                        letter-spacing: .18em; text-transform: uppercase; }
        .studio-monitor {
            border: 1px solid color-mix(in srgb, #0d9488 30%, transparent);
            background: color-mix(in srgb, #0d9488 6%, var(--background-color));
            border-radius: 16px; padding: 1rem 1.1rem; margin: .25rem 0 1rem;
        }
        .studio-kicker { color: #0d9488; font-size: .72rem; font-weight: 800;
                         letter-spacing: .12em; text-transform: uppercase; }
        .studio-status { font-weight: 750; font-size: 1.1rem; margin-top: .2rem; }
        .studio-detail { opacity: .8; font-size: .84rem; margin-top: .2rem; }
        .studio-node { flex: 1 1 150px; min-width: 140px; max-width: 240px; }
        @media (max-width: 1200px) {
            .block-container { padding-left: 1rem; padding-right: 1rem; }
        }
        @media (max-width: 700px) { .block-container { padding-top: 1rem; } }
        </style>""",
        unsafe_allow_html=True,
    )


def _step_node(step: StepView) -> str:
    color = _GRAPH_COLORS[step.state]
    weight = "700" if step.state == StepState.RUNNING else "600"
    duration = format_duration(step.duration_seconds)
    details = STEP_STATE_LABELS[step.state] + (f" · {duration}" if duration else "")
    return (
        f'<div class="studio-node" style="border:1px solid {color}66;border-left:4px solid {color};'
        f'background:color-mix(in srgb, {color} 7%, transparent);border-radius:12px;'
        f'padding:10px 12px;font-size:0.85rem">'
        f'{step.icon} <span style="font-weight:{weight}">{html.escape(step.label)}</span><br>'
        f'<span style="color:{color};font-size:0.75rem">{html.escape(details)}</span></div>'
    )


def continuation_trackers(
    service: PipelineService, group: RunGroup,
) -> list[tuple[str, RunTracker]]:
    return [
        (f"Tentativa automática {index}", RunTracker.from_events(service.runs.get_events(summary.run_id)))
        for index, summary in enumerate(group.secondary, start=1)
    ]


def render_pipeline_graph(
    tracker: RunTracker, continuations: list[tuple[str, RunTracker]] | None = None,
    *, incident_status: str | None = None,
) -> None:
    arrow = '<div aria-hidden="true" style="color:#8794a7;align-self:center;font-weight:700">→</div>'
    stage_order = list(StageName)
    intervention = stage_order.index(StageName.AGENT_INTERVENTION)
    if incident_status in {"awaiting_correction", "unresolved", "resolved"}:
        step = next(step for step in tracker.steps if step.stage == StageName.AGENT_INTERVENTION)
        if step.state == StepState.WAITING:
            step.state = StepState.SUCCEEDED

    def chain(current: RunTracker, index: int) -> str:
        steps = current.steps
        if index:
            steps = [
                step for step in steps
                if not (step.stage == StageName.AGENT_INTERVENTION and step.started_at is None)
                and not (step.stage == StageName.REVALIDATION and step.state == StepState.SKIPPED)
            ]
        if not continuations or index >= len(continuations):
            return arrow.join(_step_node(step) for step in steps)
        before = [step for step in steps if stage_order.index(step.stage) <= intervention]
        after = [step for step in steps if step not in before and step.state != StepState.SKIPPED]
        label, child = continuations[index]
        nested = (
            f'<div role="group" aria-label="{html.escape(label)}" style="max-width:100%;'
            f'border:1px dashed #0d9488;border-radius:14px;padding:10px">'
            f'<div style="font-size:.75rem;color:#0d9488;font-weight:700;margin-bottom:8px">{html.escape(label)}</div>'
            f'<div style="display:flex;flex-wrap:wrap;gap:8px">{chain(child, index + 1)}</div></div>'
        )
        return arrow.join([
            *(_step_node(step) for step in before), nested, *(_step_node(step) for step in after),
        ])

    st.markdown(
        '<div style="display:flex;flex-wrap:wrap;gap:8px;margin:0.5rem 0 1rem 0">'
        + chain(tracker, 0) + "</div>",
        unsafe_allow_html=True,
    )


def _monitor_state(
    service: PipelineService, group: RunGroup, incident: IncidentWorkflow | None, actions: list[IncidentAction],
) -> tuple[str, str, bool]:
    running_action = any(service.is_action_in_flight(action.action_id) for action in actions)
    if incident is not None:
        states = {
            "investigating": ("Agentes a investigar", "A equipa está a analisar a tentativa atual."),
            "correcting": ("Correção em processamento", "A nova tentativa está a ser processada."),
            "waiting_for_action": (
                "À espera da ação automática",
                "A sessão dos agentes está em espera enquanto a ação é processada."
                if running_action else
                "Não é possível confirmar o worker neste processo. Se parou, usa a retoma na intervenção.",
            ),
            "awaiting_correction": (
                "Correção manual necessária", "A investigação terminou; corrige o lote para iniciar nova tentativa.",
            ),
            "unresolved": ("Por resolver", "Consulta o diagnóstico e o próximo passo na intervenção."),
            "analysis_failed": ("Análise interrompida", "Consulta os erros e as opções de retoma."),
            "resolved": ("Incidente resolvido", "O resultado foi confirmado pela verificação determinística."),
        }
        title, detail = states[incident.status]
        live = running_action or group.latest.status == "running" or incident.status in {"investigating", "correcting"}
        return title, detail, live
    if group.latest.status == "running":
        return "Execução em processamento", "A execução pode estar em curso ou ter sido interrompida.", True
    if group.latest.status == "succeeded":
        return "Execução concluída", "O lote aprovado foi carregado e verificado.", False
    return (
        "Execução bloqueada" if group.latest.status == "blocked" else "Execução falhou",
        "Consulta os detalhes e os logs para identificar o problema.", False,
    )


def _step_summary(step: AgentStep) -> str:
    if step.kind == "completed":
        try:
            data = json.loads(step.message)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(data, dict) and isinstance(data.get("summary"), str):
                return data["summary"]
    return step.message


def render_activity_monitor(service: PipelineService, group: RunGroup) -> None:
    incident = service.incidents.get_for_run(group.primary.run_id)
    actions = service.actions.list_actions(incident.incident_id) if incident else []
    _, _, initial_live = _monitor_state(service, group, incident, actions)
    primary_id = group.primary.run_id
    initial_state = (group.latest.status, incident.status if incident is not None else None)

    refresh_interval = 3 if initial_live else 10

    @st.fragment(run_every=refresh_interval)
    def monitor() -> None:
        groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
        current = next((item for item in groups if item.primary.run_id == primary_id), None)
        if current is None:
            st.warning("A execução já não está disponível. Atualiza a página.")
            return
        workflow = service.incidents.get_for_run(primary_id)
        current_actions = service.actions.list_actions(workflow.incident_id) if workflow else []
        title, detail, live = _monitor_state(service, current, workflow, current_actions)
        current_state = (current.latest.status, workflow.status if workflow is not None else None)
        if current_state != initial_state or (initial_live and not live):
            st.rerun()

        st.markdown(
            '<div class="studio-monitor"><div class="studio-kicker">Acompanhar processo</div>'
            f'<div class="studio-status">{html.escape(title)}</div>'
            f'<div class="studio-detail">{html.escape(detail)}</div></div>',
            unsafe_allow_html=True,
        )
        st.caption(f"Estado consultado automaticamente a cada {refresh_interval} segundos.")
        st.markdown("**Percurso da execução**")
        primary = RunTracker.from_events(service.runs.get_events(primary_id))
        render_pipeline_graph(
            primary, continuation_trackers(service, current),
            incident_status=workflow.status if workflow is not None else None,
        )

    monitor()


def render_recent_activity(service: PipelineService, group: RunGroup) -> None:
    incident = service.incidents.get_for_run(group.primary.run_id)
    actions = service.actions.list_actions(incident.incident_id) if incident else []
    _, _, live = _monitor_state(service, group, incident, actions)
    primary_id = group.primary.run_id

    @st.fragment(run_every=3 if live else 10)
    def recent_activity() -> None:
        groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
        current = next((item for item in groups if item.primary.run_id == primary_id), None)
        if current is None:
            st.warning("A execução já não está disponível.")
            return
        sessions = [
            session for run_id in current.run_ids for session in service.incidents.list_sessions(run_id)
        ]
        steps = sorted(
            (step for session in sessions for step in service.incidents.list_steps(session.session_id)),
            key=lambda step: step.timestamp, reverse=True,
        )
        with st.expander("Atividade recente dos agentes", expanded=bool(steps)):
            if not steps:
                st.caption("Ainda não há atividade de agentes nesta execução.")
            else:
                roles = {"orchestrator": "Orquestrador", "investigation": "Investigation",
                         "remediation": "Remediation", "verification": "Verificação"}
                kinds = {"started": "iniciou", "completed": "concluiu", "tool": "usou uma tool",
                         "action": "ação", "blocked": "bloqueado", "error": "erro"}
                for step in steps[:4]:
                    st.caption(
                        f"{step.timestamp.astimezone():%H:%M:%S} · "
                        f"{roles.get(step.agent, step.agent)} · {kinds.get(step.kind, step.kind)}"
                    )
                    st.text(_step_summary(step)[:300])
                st.caption("Histórico completo nas secções abaixo.")

        events = service.runs.get_events(current.latest.run_id)
        logs = [event for event in events if event.kind.value == "log"]
        with st.expander("Logs recentes da tentativa atual"):
            if logs:
                st.code("\n".join(format_log_line(event) for event in logs[-5:]), language=None)
            else:
                st.caption("Ainda não há logs nesta tentativa.")
            st.caption("Filtros, auditoria e exportação nas secções abaixo.")

    recent_activity()


def render_steps(tracker: RunTracker) -> None:
    for step in tracker.steps:
        duration = format_duration(step.duration_seconds)
        title = f"{step.icon} {step.label}" + (f" · {duration}" if duration else "")
        with st.expander(title, expanded=step.state in _EXPANDED_STATES):
            if step.logs:
                st.code("\n".join(format_log_line(event) for event in step.logs), language=None)
            else:
                st.caption("Sem registos nesta etapa.")


def render_live(
    placeholder: Any, tracker: RunTracker, scenario_id: str, *, service: PipelineService | None = None,
    show_graph: bool = True, completed: bool = False,
) -> None:
    primary = tracker
    continuations: list[tuple[str, RunTracker]] = []
    incident = None
    if service is not None and tracker.events:
        run_id = tracker.events[0].run_id
        incident = service.incidents.get_for_run(run_id)
        if incident is not None:
            groups = group_runs(
                service.incidents.list_attempts(incident.incident_id),
                service.actions.list_actions(incident.incident_id),
            )
            group = next(group for group in groups if run_id in group.run_ids)
            if group.primary.run_id != run_id:
                primary = RunTracker.from_events(service.runs.get_events(group.primary.run_id))
            continuations = continuation_trackers(service, group)
    with placeholder.container():
        if completed:
            st.markdown(f"### Execução terminada — {scenario_id}")
        else:
            st.subheader(f"🟡 Em execução — {scenario_id}")
        current = tracker.current_step
        if completed:
            st.caption("O percurso e os logs ficam disponíveis até fechares esta janela.")
        else:
            st.caption(f"Etapa atual: **{current.label}**" if current else "A concluir a execução…")
        if show_graph:
            render_pipeline_graph(
                primary, continuations,
                incident_status=incident.status if incident is not None else None,
            )
        render_steps(primary)
        for label, child in continuations:
            with st.expander(f"Logs · {label}"):
                render_steps(child)


def _local_time(summary: RunSummary) -> str:
    return f"{summary.started_at.astimezone():%d/%m %H:%M:%S}"


def render_history(groups: list[RunGroup]) -> None:
    st.markdown("#### Execuções")
    if not groups:
        st.info("Ainda não há execuções. Escolhe um cenário e clica em **Executar pipeline**.")
        return
    statuses = [group.status for group in groups]
    st.caption("  ·  ".join(
        f"{label}: **{statuses.count(status)}**" for status, label in _HISTORY_BADGES.items()
    ))
    by_id = {group.primary.run_id: group for group in groups}
    roots = {run_id: group.primary.run_id for group in groups for run_id in group.run_ids}
    # A widget's value can only be changed before it is created in the rerun.
    if NEXT_SELECTION_KEY in st.session_state:
        requested = st.session_state.pop(NEXT_SELECTION_KEY)
        st.session_state[SELECTED_KEY] = roots.get(requested, requested)
    elif SELECTED_KEY in st.session_state:
        selected = st.session_state[SELECTED_KEY]
        st.session_state[SELECTED_KEY] = roots.get(selected, selected)
    if st.session_state.get(SELECTED_KEY) not in by_id:
        st.session_state.pop(SELECTED_KEY, None)
    st.radio(
        "Execução selecionada",
        options=list(by_id),
        key=SELECTED_KEY,
        label_visibility="collapsed",
        format_func=lambda run_id: (
            f"{_HISTORY_BADGES[by_id[run_id].status]} · "
            f"{by_id[run_id].primary.scenario_id} · {_local_time(by_id[run_id].primary)}"
            + (f" · +{len(by_id[run_id].secondary)} automática(s)" if by_id[run_id].secondary else "")
        ),
    )


def render_run(
    result: PipelineRun, summary: RunSummary, *,
    continuations: list[tuple[str, RunTracker]] | None = None,
    current: RunSummary | None = None,
    incident_status: str | None = None,
    show_graph: bool = True,
) -> None:
    tracker = RunTracker.from_events(result.events)

    if continuations and current is not None and current.status == "running":
        status_label = "🟡 Remediação automática em curso"
    elif continuations and current is not None and current.status == "succeeded":
        status_label = "✅ Concluída após remediação"
    elif continuations and current is not None:
        status_label = f"{_HISTORY_BADGES[current.status]} após remediação automática"
    else:
        status_label = _HISTORY_BADGES[current.status if current else summary.status]
    st.subheader(f"{status_label} — {result.scenario_id}")
    st.caption(
        f"Tentativa inicial `{result.run_id}` · pipeline `{result.pipeline_id}` "
        f"(versão `{summary.pipeline_version}`) · iniciada {_local_time(summary)} · "
        f"qualidade inicial `{result.quality_status.value}`"
    )
    if continuations:
        st.caption(
            f"Tentativa inicial: {_HISTORY_BADGES[summary.status]} · "
            f"resultado mais recente: {_HISTORY_BADGES[current.status if current else summary.status]} · "
            f"{len(continuations)} tentativa(s) automática(s)."
        )
        if current is not None:
            st.caption(f"Qualidade após remediação: `{current.quality_status.value}`.")
        if show_graph:
            render_pipeline_graph(tracker, continuations, incident_status=incident_status)
        with st.expander("Métricas e resultado da execução principal"):
            render_result_details(result)
    else:
        render_result_details(result, graph=tracker if show_graph else None)


def render_result_details(result: PipelineRun, *, graph: RunTracker | None = None) -> None:
    metrics = run_metrics(result)
    cards = [*st.columns(3), *st.columns(3)]
    cards[0].metric("Registos recebidos", metrics.records_received)
    cards[1].metric("Registos carregados", metrics.records_loaded)
    cards[2].metric("Duração", format_duration(metrics.duration_seconds) or "0 ms")
    cards[3].metric("Regras falhadas", metrics.rules_failed)
    cards[4].metric("Linhas afetadas", metrics.rows_affected)
    cards[5].metric("Atraso (min)", metrics.delay_minutes)

    if graph is not None:
        render_pipeline_graph(graph)
    if result.incident is not None:
        st.warning(f"Incidente detetado nesta tentativa: `{result.incident.kind}` — {result.incident.summary}")
    for error in result.errors:
        st.error(error)

    if result.findings:
        st.markdown("#### Regras que falharam")
        st.dataframe(
            [
                {
                    "Regra": finding.rule_id,
                    "Nome": finding.rule_name,
                    "Severidade": finding.severity.value,
                    "Linhas afetadas": finding.affected_rows,
                    "Índices": ", ".join(map(str, finding.row_indexes)),
                    "Mensagem": finding.message,
                }
                for finding in result.findings
            ],
            hide_index=True,
            width="stretch",
        )

def render_data(result: PipelineRun) -> None:
    selected = st.selectbox(
        "Vista dos dados", ["Recebidos", "Transformados", "Carregados"], key=f"data_view_{result.run_id}",
    )
    records = {
        "Recebidos": result.input_records, "Transformados": result.records, "Carregados": result.output_records,
    }[selected]
    if records:
        st.dataframe(records, hide_index=True, width="stretch")
    else:
        st.info("Não existem registos nesta vista.")
    st.download_button(
        "Descarregar execução (JSON)", result.model_dump_json(indent=2),
        file_name=f"run-{result.run_id}.json", mime="application/json",
        key=f"download_run_{result.run_id}",
    )
