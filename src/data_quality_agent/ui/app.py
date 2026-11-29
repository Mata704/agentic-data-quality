"""Data Quality Studio. Start with `uv run --locked data-quality-ui`."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import streamlit as st

from data_quality_agent.corrections import MAX_BATCH_BYTES, parse_corrected_batch
from data_quality_agent.harness.model import configured_model, validate_model_name
from data_quality_agent.harness.policies import PolicyDenied
from data_quality_agent.harness.team import AgentExecutionError
from data_quality_agent.persistence.memory import MemoryRepository
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR, load_scenario
from data_quality_agent.simulator.models import PipelineEvent, Scenario
from data_quality_agent.ui.components import (
    NEXT_SELECTION_KEY, SELECTED_KEY, apply_theme, continuation_trackers, render_data,
    render_activity_monitor, render_history, render_live, render_result_details, render_run, select_model,
    render_recent_activity,
)
from data_quality_agent.ui.evaluations import render_evaluations
from data_quality_agent.ui.incidents import render_incident
from data_quality_agent.ui.observability import (
    render_group_agents, render_group_logs,
)
from data_quality_agent.ui.view_model import RunTracker, group_runs

DEFAULT_SCENARIO = "healthy-orders"
_NEW_RUN_DIALOG_KEY = "show_new_run_dialog"
_NEW_RUN_DIALOG_SEEN_KEY = "new_run_dialog_seen"
_COMPLETED_DIALOG_RUN_KEY = "completed_dialog_run"


def load_scenarios() -> dict[str, tuple[Path, Scenario]]:
    scenarios = {}
    for path in sorted(SCENARIOS_DIR.glob("*.json")):
        scenario = load_scenario(path)
        scenarios[scenario.scenario_id] = (path, scenario)
    return dict(sorted(scenarios.items(), key=lambda item: item[0] != DEFAULT_SCENARIO))


def execute_run(
    scenario: Scenario, service: PipelineService, model_name: str, payload: str | None = None,
) -> None:
    placeholder = st.empty()
    tracker = RunTracker()

    def on_event(event: PipelineEvent) -> None:
        tracker.apply(event)
        render_live(placeholder, tracker, scenario.scenario_id, service=service)

    try:
        model_name = validate_model_name(model_name)
        records = parse_corrected_batch(payload) if payload is not None else None
        result = service.run(
            scenario, input_records=records, on_event=on_event,
        )
    except (OSError, ValueError) as error:
        st.error(f"A execução não terminou: {error}")
        return
    st.session_state[_COMPLETED_DIALOG_RUN_KEY] = result.run_id
    st.session_state[NEXT_SELECTION_KEY] = result.run_id
    if result.incident is not None:
        try:
            service.analyze(result.run_id, configured_model(model_name), on_event=on_event)
        except (AgentExecutionError, OSError, ValueError) as error:
            st.session_state["execution_error"] = f"Não foi possível concluir a investigação automática: {error}"
    st.rerun()


def _new_run_form(service: PipelineService) -> None:
    completed_run_id = st.session_state.get(_COMPLETED_DIALOG_RUN_KEY)
    completed = completed_run_id is not None
    model_name = select_model(key="execution", disabled=completed)
    mode = st.radio(
        "Origem dos dados", ["Cenário de exemplo", "Lote próprio"], horizontal=True, key="input_mode",
        disabled=completed,
    )
    payload = None
    uploaded = None
    if mode == "Cenário de exemplo":
        scenarios = load_scenarios()
        scenario_id = st.selectbox("Cenário", options=list(scenarios), key="scenario", disabled=completed)
        _, scenario = scenarios[scenario_id]
        st.caption(scenario.description)
        if scenario.faults:
            st.caption("Falhas simuladas: " + ", ".join(fault.kind.value for fault in scenario.faults))
    else:
        scenario = Scenario(
            scenario_id="user-orders", pipeline_id="orders_daily", seed=0,
            description="User-submitted batch, without injected faults.", faults=[],
        )
        st.info(
            "Pipeline orders_daily · sem falhas injetadas · limite de 1 MB. "
            "Usa apenas dados sintéticos; as correções posteriores ficam ligadas ao mesmo incidente."
        )
    with st.form("start_pipeline"):
        if mode == "Lote próprio":
            uploaded = st.file_uploader(
                "Lote JSON", type=["json"], key="new_batch_upload", disabled=completed,
            )
            payload = st.text_area(
                "Ou cola o lote JSON", value="[]", height=140, key="new_batch_json",
                help="Lista de objetos com order_id, customer_id, amount e status. O ficheiro tem prioridade.",
                disabled=completed,
            )
        submitted = st.form_submit_button(
            "▶ Executar pipeline", type="primary", key="execute_pipeline", disabled=completed,
        )
    if submitted:
        if uploaded is not None:
            if uploaded.size > MAX_BATCH_BYTES:
                st.error("O lote excede o limite de 1 MB.")
                return
            try:
                payload = uploaded.getvalue().decode("utf-8-sig")
            except UnicodeError:
                st.error("O ficheiro deve estar codificado em UTF-8.")
                return
        execute_run(scenario, service, model_name, payload)
    if completed_run_id is not None:
        events = service.runs.get_events(completed_run_id)
        if not events:
            st.error("O resultado da execução já não está disponível.")
        else:
            incident = service.incidents.get_for_run(completed_run_id)
            current = service.runs.get_summary(incident.latest_run_id if incident else completed_run_id)
            if (
                current is not None and current.status in {"blocked", "failed"}
                and (incident is None or incident.status != "resolved")
            ):
                state = "está bloqueada" if current.status == "blocked" else "falhou"
                st.error(
                    f"**A execução {state}.** "
                    "Fecha esta janela e, na página **Execuções**, abre o separador "
                    "**⚠️ Remediação** desta execução para consultar as ações que precisas de tomar "
                    "(investigação, correção ou aprovações)."
                )
            render_live(
                st.empty(), RunTracker.from_events(events), scenario.scenario_id,
                service=service, completed=True,
            )


@st.dialog("Nova execução", width="large", dismissible=False)
def _new_run_dialog(service: PipelineService) -> None:
    _new_run_form(service)
    if st.button("Fechar", key="close_new_run_dialog"):
        st.session_state[_NEW_RUN_DIALOG_KEY] = False
        st.session_state.pop(_COMPLETED_DIALOG_RUN_KEY, None)
        st.rerun()


def _memory(service: PipelineService) -> None:
    st.header("Memória")
    st.caption(
        "Esta área reúne a memória de todas as pipelines. As notas são partilhadas entre execuções "
        "da mesma pipeline, guardadas automaticamente por 30 dias e usadas apenas como contexto. "
        "Uma pessoa pode invalidar uma nota com motivo; o nome indicado não é autenticado."
    )
    scope = st.selectbox(
        "Notas", ["Ativas", "Todas (inclui expiradas e invalidadas)"], key="memory_scope",
    )
    repository = MemoryRepository(service.database)
    memories = repository.list_all(active_only=scope == "Ativas")
    if not memories:
        st.info("Não existem notas neste âmbito.")
    else:
        st.dataframe([
            {
                "Pipeline": memory.pipeline_id, "ID": memory.memory_id,
                "Nota": memory.content, "Origem": memory.source_ref,
                "Autor": memory.created_by,
                "Criada (UTC)": memory.created_at.isoformat(), "Válida até (UTC)": memory.valid_until.isoformat(),
                "Estado": (
                    "invalidada" if memory.invalidated_at else
                    "expirada" if memory.valid_until <= datetime.now(timezone.utc) else "ativa"
                ),
                "Invalidada por": memory.invalidated_by or "",
                "Tipo": memory.invalidated_by_type or "",
                "Motivo": memory.invalidation_reason or "",
                "Evidência da invalidação": memory.invalidation_source_ref or "",
                "Tentativa da invalidação": memory.invalidation_run_id or "",
                "Invalidada (UTC)": memory.invalidated_at.isoformat() if memory.invalidated_at else "",
            } for memory in memories
        ], hide_index=True, width="stretch")
        for memory in memories:
            if memory.invalidated_at is not None:
                continue
            with st.expander(f"Invalidar nota {memory.memory_id}"):
                with st.form(f"invalidate_memory_{memory.memory_id}"):
                    author = st.text_input("Nome do responsável", max_chars=100, key=f"memory_author_{memory.memory_id}")
                    reason = st.text_area("Motivo", max_chars=500, key=f"memory_reason_{memory.memory_id}")
                    if st.form_submit_button("Invalidar nota", key=f"submit_memory_{memory.memory_id}"):
                        try:
                            repository.invalidate_by_user(
                                memory.memory_id, pipeline_id=memory.pipeline_id,
                                reason=reason, invalidated_by=author,
                            )
                        except (PolicyDenied, ValueError) as error:
                            st.error(str(error))
                        else:
                            st.rerun()


def _executions(service: PipelineService) -> None:
    groups = group_runs(service.runs.list_runs(limit=None), service.actions.list_actions())
    if st.button("＋ Nova execução", key="new_run", type="primary"):
        st.session_state.pop(_COMPLETED_DIALOG_RUN_KEY, None)
        st.session_state[_NEW_RUN_DIALOG_KEY] = True
    if not groups and not st.session_state.get(_NEW_RUN_DIALOG_SEEN_KEY):
        st.session_state[_NEW_RUN_DIALOG_SEEN_KEY] = True
        st.session_state[_NEW_RUN_DIALOG_KEY] = True
    if st.session_state.get(_NEW_RUN_DIALOG_KEY):
        _new_run_dialog(service)
    history, detail = st.columns([1.25, 3], gap="medium")
    with history:
        with st.container(border=True):
            render_history(groups)
    with detail:
        if not groups:
            st.info("Inicia uma execução para consultar os resultados.")
            return
        selected_id = st.session_state.get(SELECTED_KEY, groups[0].primary.run_id)
        group = next(group for group in groups if group.primary.run_id == selected_id)
        summary = group.primary
        render_activity_monitor(service, group)
        result = service.runs.get_run(selected_id)
        incident = service.incidents.get_for_run(selected_id)
        remediation_label = (
            "⚠️ Remediação"
            if group.status in {"blocked", "failed"} and (incident is None or incident.status != "resolved")
            else "Remediação"
        )
        principal, remediation, observability = st.tabs([
            "Execução principal", remediation_label, "Observabilidade",
        ])
        with principal:
            if summary.status == "running":
                st.warning(
                    "Esta execução ainda não tem resultado final: pode estar em curso ou ter sido interrompida. "
                    "O estado e os logs são consultados automaticamente, sem repetir a execução."
                )
                render_live(
                    st.empty(), RunTracker.from_events(service.runs.get_events(selected_id)), summary.scenario_id,
                    service=service, show_graph=False,
                )
            elif result is None:
                st.error("A execução selecionada não está disponível.")
            else:
                render_run(
                    result, summary, continuations=continuation_trackers(service, group), current=group.latest,
                    show_graph=False,
                )
                render_data(result)
                pipeline = service.runs.get_pipeline(result.pipeline_id, summary.pipeline_version)
                with st.expander("Regras desta execução"):
                    if pipeline is not None:
                        st.json(pipeline.model_dump(mode="json"))
                    else:
                        st.error("A definição histórica desta execução não foi encontrada.")
        with remediation:
            if result is None:
                st.info("A remediação fica disponível após o resultado da execução principal.")
            elif incident is None:
                st.success("Sem incidente. A qualidade passou e a entrega foi verificada.")
            else:
                render_incident(service, result)
            for index, secondary in enumerate(group.secondary, start=1):
                with st.expander(f"Dados e métricas · Tentativa automática {index}"):
                    st.caption(f"ID técnico: `{secondary.run_id}` · estado `{secondary.status}`")
                    child = service.runs.get_run(secondary.run_id)
                    if child is None:
                        st.warning("Esta tentativa ainda não tem resultado final; consulta os seus logs.")
                    else:
                        render_result_details(child)
                        render_data(child)
        with observability:
            render_recent_activity(service, group)
            st.caption(
                "Agentes, tokens, logs e auditoria apenas desta execução e das suas tentativas automáticas. "
                "O consumo e os registos estão separados por tentativa."
            )
            render_group_agents(service, group, key=selected_id)
            render_group_logs(service, group, key=selected_id)


def _clean_workspace() -> None:
    page = st.session_state.get("workspace_page", "Execuções")
    try:
        PipelineService().clean()
    except (OSError, ValueError, sqlite3.Error) as error:
        st.session_state["execution_error"] = (
            f"Não foi possível concluir a limpeza; alguns dados podem já ter sido apagados: {error}"
        )
        return
    st.session_state.clear()
    st.session_state["workspace_page"] = page
    st.session_state[_NEW_RUN_DIALOG_SEEN_KEY] = True


@st.dialog("Limpar dados", width="small", dismissible=False)
def _confirm_clean_dialog() -> None:
    st.warning(
        "Limpeza irreversível: apaga os dados, logs, memória, aprovações e relatórios "
        "da base de controlo, o warehouse e os dados de todas as avaliações na mesma pasta. "
        "Confirma apenas quando não houver execuções em curso."
    )
    st.caption("Os cenários, lotes de exemplo e a origem MCP não são alterados.")
    cleaning = st.session_state.get("cleanup_in_progress", False)
    if cleaning:
        st.markdown(
            "<style>"
            ".st-key-confirm_clean_workspace [data-testid='stIconMaterial'] "
            "{animation:clean-spin 1s linear infinite;}"
            "@keyframes clean-spin {to {transform:rotate(360deg);}}"
            "</style>",
            unsafe_allow_html=True,
        )
    if error := st.session_state.pop("clean_dialog_error", None):
        st.error(error)
    cancel, confirm = st.columns(2)
    with cancel:
        if st.button("Cancelar", key="cancel_clean_workspace", width="stretch", disabled=cleaning):
            st.session_state.pop("confirm_clean", None)
            st.rerun()
    with confirm:
        if st.button(
            "Confirmar limpeza", key="confirm_clean_workspace", type="primary", width="stretch",
            disabled=cleaning, icon=":material/progress_activity:" if cleaning else None,
        ):
            st.session_state["cleanup_in_progress"] = True
            st.rerun()
    if cleaning:
        _clean_workspace()
        if "confirm_clean" in st.session_state:
            st.session_state.pop("cleanup_in_progress", None)
            st.session_state["clean_dialog_error"] = st.session_state.pop("execution_error")
        st.rerun()


def main() -> None:
    st.set_page_config(page_title="Data Quality Studio", page_icon="🧪", layout="wide")
    apply_theme()
    with st.sidebar:
        st.markdown('<div class="studio-label">Data Quality</div>', unsafe_allow_html=True)
        st.title("Studio")
        if st.session_state.get("workspace_page") == "Observabilidade":
            st.session_state["workspace_page"] = "Execuções"
        page = st.radio(
            "Área de trabalho", ["Execuções", "Avaliação", "Memória"], key="workspace_page",
        )
        st.divider()
        st.caption("Incidentes são investigados automaticamente com agentes (OpenAI).")
        st.caption("Tokens de entrada/saída e modelos utilizados. Sem custos monetários.")
        if st.button("Clean", key="clean_workspace", width="stretch"):
            st.session_state["confirm_clean"] = True
    if st.session_state.get("confirm_clean"):
        _confirm_clean_dialog()
    st.title("Data Quality Studio")
    st.caption("Acompanha cada etapa, dos dados à investigação e à entrega verificada.")
    if "execution_error" in st.session_state:
        st.error(st.session_state.pop("execution_error"))
    try:
        service = PipelineService()
    except (OSError, ValueError, sqlite3.Error) as error:
        st.error(f"Não foi possível abrir a base de controlo: {error}")
        return
    if page == "Avaliação":
        render_evaluations(service)
    elif page == "Memória":
        _memory(service)
    else:
        _executions(service)


main()
