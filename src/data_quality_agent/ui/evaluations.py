"""Launch evaluations, retain their history and inspect each case without polluting live runs."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import json
from queue import Empty, Queue
import sqlite3
from pathlib import Path

import streamlit as st

from data_quality_agent.evaluation import load_cases
from data_quality_agent.evaluation.models import EvaluationComparison, EvaluationReport
from data_quality_agent.evaluation.runner import evaluate_comparison
from data_quality_agent.evaluation.storage import EvaluationRepository
from data_quality_agent.harness.model import DEFAULT_MODEL, SUGGESTED_MODELS, configured_model
from data_quality_agent.persistence.audit import AuditRepository
from data_quality_agent.persistence.database import Database
from data_quality_agent.persistence.telemetry import TelemetryRepository
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.engine import SCENARIOS_DIR, load_scenario
from data_quality_agent.ui.observability import _tokens, incident_run_ids, render_agents, render_logs, render_usage
from data_quality_agent.ui.view_model import format_duration

_EVALUATION_JOB_KEY = "active_evaluation_job"
_EVALUATION_STATUS_KEY = "evaluation_status"
_HIDE_PREVIOUS_EVALUATION_KEY = "hide_previous_evaluation"
_EVALUATION_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="data-quality-evaluation")


@dataclass
class _EvaluationJob:
    future: Future[tuple[str, str | None]]
    progress: Queue[str]
    latest_message: str = "A iniciar a avaliação…"


def _run_evaluation(
    models: list[str],
    scenario_ids: list[str],
    database_path: Path,
    workdir: Path,
    progress: Queue[str],
) -> tuple[str, str | None]:
    report = evaluate_comparison(
        models, scenario_ids=scenario_ids, workdir=workdir, on_progress=progress.put,
    )
    evaluation_id = EvaluationRepository(Database(database_path)).save(report)
    return evaluation_id, report.error


def _build_evaluation_logs(
    saved: EvaluationReport | EvaluationComparison, evaluation_id: str,
) -> str:
    reports = saved.reports if isinstance(saved, EvaluationComparison) else [saved]
    evaluation_cases = {case.scenario_id: case for case in load_cases()}
    cases = []
    for report in reports:
        for result in report.results:
            run_ids: list[str] = []
            run_details = []
            pipeline_events = []
            agent_sessions = []
            tool_calls = []
            actions = []
            quarantined_records = []
            model_calls = result.model_calls
            incident_workflow = None
            database_path = result.control_database
            if database_path is not None and Path(database_path).is_file():
                service = PipelineService(database_path)
                if result.run_id is not None:
                    run_ids = incident_run_ids(service, result.run_id)
                    incident = service.incidents.get_for_run(result.run_id)
                    incident_workflow = (
                        incident.model_dump(mode="json") if incident is not None else None
                    )
                    for run_id in run_ids:
                        summary = service.runs.get_summary(run_id)
                        if summary is None:
                            continue
                        pipeline = service.runs.get_pipeline(summary.pipeline_id, summary.pipeline_version)
                        stored_incident = service.runs.get_incident(run_id)
                        run_details.append({
                            "summary": summary.model_dump(mode="json"),
                            "stages": [
                                stage.model_dump(mode="json") for stage in service.runs.get_stages(run_id)
                            ],
                            "findings": [
                                finding.model_dump(mode="json") for finding in service.runs.get_findings(run_id)
                            ],
                            "incident": (
                                stored_incident.model_dump(mode="json") if stored_incident is not None else None
                            ),
                            "pipeline_definition": (
                                pipeline.model_dump(mode="json") if pipeline is not None else None
                            ),
                        })
                    pipeline_events = [
                        event.model_dump(mode="json")
                        for run_id in run_ids
                        for event in service.runs.get_events(run_id)
                    ]
                    agent_sessions = [
                        {
                            "session": session.model_dump(mode="json"),
                            "steps": [
                                step.model_dump(mode="json")
                                for step in service.incidents.list_steps(session.session_id)
                            ],
                        }
                        for run_id in run_ids
                        for session in service.incidents.list_sessions(run_id)
                    ]
                    tool_calls = [
                        call.model_dump(mode="json")
                        for call in AuditRepository(service.database).list_calls(run_ids=run_ids, limit=None)
                    ]
                    incident = service.incidents.get_for_run(result.run_id)
                    if incident is not None:
                        actions = [
                            action.model_dump(mode="json")
                            for action in service.actions.list_actions(incident.incident_id)
                        ]
                        failed_records = service.actions.list_failed_records(incident.incident_id)
                        quarantined_records = []
                        for failed_record in failed_records:
                            source_records = service.runs.get_records(failed_record.source_run_id, "ingested")
                            duplicate_positions = [
                                position
                                for position, record in enumerate(source_records)
                                if position < failed_record.position and record == failed_record.record
                            ]
                            quarantined_records.append({
                                "source_run_id": failed_record.source_run_id,
                                "position": failed_record.position,
                                "action_id": failed_record.action_id,
                                "rule_ids": failed_record.rule_ids,
                                "status": failed_record.status,
                                "exact_duplicate_of_positions": duplicate_positions,
                            })
                    stored_calls = TelemetryRepository(service.database).list_calls(run_ids=run_ids)
                    if stored_calls:
                        model_calls = stored_calls

            evaluation_case = result.evaluation_case or evaluation_cases.get(result.scenario_id)
            scenario = result.scenario
            scenario_context_source = "evaluation_snapshot" if scenario is not None else "unavailable"
            if scenario is None and evaluation_case is not None:
                scenario = load_scenario(SCENARIOS_DIR / evaluation_case.scenario_file)
                scenario_context_source = "current_bundle_fallback"
            cases.append({
                "model_name": report.model_name,
                "mode": report.mode,
                "split": report.split,
                "evaluation_case": (
                    evaluation_case.model_dump(mode="json") if evaluation_case is not None else None
                ),
                "scenario": scenario.model_dump(mode="json") if scenario is not None else None,
                "scenario_context_source": scenario_context_source,
                "result": result.model_dump(
                    mode="json", exclude={"control_database", "model_calls"},
                ),
                "run_ids": run_ids,
                "incident_workflow": incident_workflow,
                "run_details": run_details,
                "pipeline_events": pipeline_events,
                "agent_sessions": agent_sessions,
                "tool_calls": tool_calls,
                "actions": actions,
                "quarantined_records": quarantined_records,
                "model_calls": [call.model_dump(mode="json") for call in model_calls],
                "local_logs_available": bool(run_ids),
            })

    return json.dumps({
        "format_version": 2,
        "evaluation": {
            "id": evaluation_id,
            "started_at": saved.started_at.isoformat(),
            "finished_at": saved.finished_at.isoformat(),
            "requested_models": (
                saved.requested_models if isinstance(saved, EvaluationComparison)
                else [saved.model_name] if saved.model_name else []
            ),
            "error": saved.error if isinstance(saved, EvaluationComparison) else None,
        },
        "reports": [
            report.model_dump(mode="json", exclude={"results"}) for report in reports
        ],
        "cases": cases,
        "notice": (
            "Inclui a especificação e configuração do cenário, resultados, etapas, findings, incidentes, "
            "ações, chamadas às ferramentas com resumos sanitizados dos resultados, passos dos agentes "
            "e telemetria disponíveis. Não inclui "
            "prompts/respostas brutas do modelo nem valores dos registos em quarentena; estes últimos "
            "são representados por posição, regras, estado e ligações a duplicados exatos. Cenários antigos "
            "sem snapshot guardado usam a definição atual, assinalada em scenario_context_source."
        ),
    }, indent=2, ensure_ascii=False)


def _show_evaluation_progress(job: _EvaluationJob) -> None:
    status = st.status(job.latest_message, expanded=True)

    def show_message(message: str) -> None:
        job.latest_message = message
        status.update(label=message)
        status.write(message)

    while not job.future.done():
        try:
            show_message(job.progress.get(timeout=0.25))
        except Empty:
            continue
    while True:
        try:
            show_message(job.progress.get_nowait())
        except Empty:
            break

    try:
        evaluation_id, comparison_error = job.future.result()
    except (OSError, ValueError, sqlite3.Error) as error:
        label = "A avaliação não terminou."
        status.update(label=label, state="error")
        st.session_state[_EVALUATION_STATUS_KEY] = (label, "error", str(error))
    else:
        st.session_state["selected_evaluation"] = evaluation_id
        st.session_state[_HIDE_PREVIOUS_EVALUATION_KEY] = False
        if comparison_error:
            label = "A comparação foi interrompida; consulta o relatório parcial."
            status.update(
                label=label,
                state="error",
                expanded=True,
            )
            st.session_state[_EVALUATION_STATUS_KEY] = (label, "error", comparison_error)
        else:
            label = "Avaliação concluída."
            status.update(label=label, state="complete", expanded=False)
            st.session_state[_EVALUATION_STATUS_KEY] = (label, "complete", None)
    finally:
        st.session_state.pop(_EVALUATION_JOB_KEY, None)
    st.rerun()


def render_evaluations(service: PipelineService) -> None:
    st.header("Avaliação")
    st.caption(
        "Espaço separado para testar cenários, analisar resultados e comparar com as expectativas. "
        "As bases de cada caso ficam separadas das execuções operacionais."
    )
    repository = EvaluationRepository(service.database)
    cases = load_cases()
    with st.container(border=True):
        st.markdown("#### Preparar avaliação")
        if st.session_state.get(_EVALUATION_JOB_KEY) is not None:
            st.info("Avaliação em curso em segundo plano; o resultado anterior está oculto.")
        else:
            selected = st.multiselect(
                "Cenários a avaliar", [case.scenario_id for case in cases],
                default=[case.scenario_id for case in cases], key="evaluation_cases",
            )
            selected_models = st.multiselect(
                "Modelos OpenAI", SUGGESTED_MODELS, default=[DEFAULT_MODEL], key="evaluation_models",
                help=(
                    "gpt-6-luna é o predefinido e a opção económica para tarefas focadas; "
                    "gpt-4.1-mini continua disponível; gpt-6.2-sol oferece maior capacidade."
                ),
            )
            custom_models = st.text_input(
                "Outros modelos (opcional)", key="evaluation_custom_models",
                help="Identificadores OpenAI separados por vírgulas.",
            )
            st.caption(
                "Escolhe entre um e três modelos. Os agentes são avaliados nos mesmos cenários; "
                "as chamadas podem consumir tokens e ter custos."
            )
            if st.button("Executar avaliação", type="primary", key="execute_evaluation"):
                if not selected:
                    st.error("Seleciona pelo menos um cenário.")
                else:
                    try:
                        names = [
                            *selected_models, *(name.strip() for name in custom_models.split(",") if name.strip()),
                        ]
                        if not 1 <= len(names) <= 3 or len(set(names)) != len(names):
                            raise ValueError("Seleciona entre um e três modelos distintos.")
                        models = [configured_model(name) for name in names]
                        progress: Queue[str] = Queue()
                        future = _EVALUATION_EXECUTOR.submit(
                            _run_evaluation,
                            models,
                            list(selected),
                            service.database.path,
                            service.database.path.resolve().parent / "evaluations",
                            progress,
                        )
                    except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                        st.error(f"A avaliação não terminou: {error}")
                    else:
                        st.session_state.pop(_EVALUATION_STATUS_KEY, None)
                        st.session_state.pop("selected_evaluation", None)
                        st.session_state[_HIDE_PREVIOUS_EVALUATION_KEY] = True
                        st.session_state[_EVALUATION_JOB_KEY] = _EvaluationJob(future, progress)
                        st.rerun()

    final_status = st.session_state.pop(_EVALUATION_STATUS_KEY, None)
    if final_status is not None:
        label, state, detail = final_status
        st.status(label, state=state, expanded=state == "error")
        if detail:
            st.error(detail)

    job = st.session_state.get(_EVALUATION_JOB_KEY)
    if job is not None:
        _show_evaluation_progress(job)

    history = repository.list_reports()
    if not history:
        st.info("Ainda não existem avaliações guardadas.")
        return
    by_id = dict(history)
    if st.session_state.get("selected_evaluation") not in by_id:
        st.session_state.pop("selected_evaluation", None)
    hide_previous = st.session_state.get(_HIDE_PREVIOUS_EVALUATION_KEY, False)
    evaluation_id = st.selectbox(
        "Histórico de avaliações", list(by_id), key="selected_evaluation",
        index=None if hide_previous else 0,
        format_func=lambda value: f"{by_id[value].started_at.astimezone():%d/%m %H:%M:%S} · {value[:8]}",
    )
    if evaluation_id is None:
        st.info("O resultado anterior foi limpo; escolhe uma avaliação no histórico para voltar a consultá-la.")
        return
    st.session_state[_HIDE_PREVIOUS_EVALUATION_KEY] = False
    saved = by_id[evaluation_id]
    st.download_button(
        "Descarregar relatório de avaliação", saved.model_dump_json(indent=2),
        file_name=f"evaluation-{evaluation_id}.json", mime="application/json", key="evaluation_download",
    )
    st.download_button(
        "Descarregar logs completos da avaliação",
        _build_evaluation_logs(saved, evaluation_id),
        file_name=f"evaluation-{evaluation_id}-logs.json",
        mime="application/json",
        key=f"evaluation_logs_download_{evaluation_id}",
    )
    if isinstance(saved, EvaluationComparison):
        if saved.error:
            st.error(f"Comparação interrompida: {saved.error}")
        if not saved.reports:
            st.info("Nenhum modelo concluiu uma avaliação.")
            return
        st.markdown("#### Comparação entre modelos")
        st.dataframe([
            {
                "Modelo": item.model_name, "Aprovados": item.passed_cases, "Reprovados": item.failed_cases,
                "Casos executados": len(item.results),
                "Duração": format_duration((item.finished_at - item.started_at).total_seconds()),
                "Pedidos": sum(len(result.model_calls) for result in item.results),
                "Tokens entrada": _tokens(
                    [call for result in item.results for call in result.model_calls], "input_tokens",
                ),
                "Tokens saída": _tokens(
                    [call for result in item.results for call in result.model_calls], "output_tokens",
                ),
            } for item in saved.reports
        ], hide_index=True, width="stretch")
        st.dataframe([
            {
                "Modelo": item.model_name, "Cenário": result.scenario_id, "Verificação": check.name,
                "Passou": check.passed, "Esperado": str(check.expected), "Observado": str(check.actual),
            }
            for item in saved.reports for result in item.results for check in result.checks
        ], hide_index=True, width="stretch")
        report_index = st.selectbox(
            "Detalhe do modelo", range(len(saved.reports)), key=f"comparison_model_{evaluation_id}",
            format_func=lambda index: saved.reports[index].model_name or "sem modelo",
        )
        report = saved.reports[report_index]
    else:
        report = saved
    _render_report(report, evaluation_id)


def _render_report(report: EvaluationReport, evaluation_id: str) -> None:
    cards = st.columns(4)
    cards[0].metric("Casos aprovados", report.passed_cases)
    cards[1].metric("Casos reprovados", report.failed_cases)
    cards[2].metric("Taxa de aprovação", f"{report.passed_cases / len(report.results):.0%}" if report.results else "N/D")
    cards[3].metric("Duração da avaliação", format_duration((report.finished_at - report.started_at).total_seconds()))
    if report.failed_cases:
        st.warning("Há casos que não cumprem as expectativas. Consulta o detalhe e os logs.")
    else:
        st.success("Todos os casos selecionados passaram.")
    st.caption(
        f"Modo: {report.mode} · modelo: {report.model_name or 'sem modelo'} · "
        "Não é uma pontuação semântica do diagnóstico."
    )
    st.dataframe([
        {
            "Cenário": result.scenario_id, "Aprovado": result.passed,
            "Duração": format_duration(result.duration_ms / 1000) if result.duration_ms is not None else "N/D",
            "Verificações falhadas": sum(not check.passed for check in result.checks),
            "Retries de validação": sum(d.kind == "validation_retry" for d in result.agent_diagnostics),
            "Pedidos ao modelo": len(result.model_calls), "Erro": result.error_type,
        }
        for result in report.results
    ], hide_index=True, width="stretch")
    with st.expander("Consumo de todos os casos"):
        render_usage(
            [call for result in report.results for call in result.model_calls],
            key=f"evaluation_{evaluation_id}",
        )
    if not report.results:
        st.info("Não há resultados de casos para este modelo.")
        return
    case_id = st.selectbox(
        "Detalhe do caso", [result.scenario_id for result in report.results],
        key=f"evaluation_case_{evaluation_id}",
    )
    result = next(result for result in report.results if result.scenario_id == case_id)
    st.dataframe([
        {
            "Verificação": check.name, "Passou": check.passed,
            "Esperado": str(check.expected), "Observado": str(check.actual),
        }
        for check in result.checks
    ], hide_index=True, width="stretch")
    if result.error_type:
        st.warning(
            f"Este caso foi contado como reprovado ({result.error_type}); a comparação prosseguiu."
        )
        if result.error_message:
            st.caption(result.error_message)
    if result.agent_diagnostics:
        with st.expander("Diagnósticos dos agentes"):
            st.dataframe([
                {
                    "Agente": diagnostic.agent,
                    "Evento": (
                        "Retry de validação"
                        if diagnostic.kind == "validation_retry" else "Erro do modelo"
                    ),
                    "Tentativa": diagnostic.attempt_run_id,
                    "Hora": diagnostic.timestamp.isoformat(),
                    "Motivo": diagnostic.message,
                }
                for diagnostic in result.agent_diagnostics
            ], hide_index=True, width="stretch")
    if result.control_database is None or not Path(result.control_database).is_file():
        st.info("Os dados detalhados deste caso não estão disponíveis; o relatório e a telemetria mantêm-se guardados.")
        return
    case_service = PipelineService(result.control_database)
    if result.run_id is not None:
        ids = incident_run_ids(case_service, result.run_id)
        with st.expander("Logs e auditoria do caso", expanded=not result.passed):
            render_logs(case_service, ids, key=f"eval_{evaluation_id}_{case_id}")
        with st.expander("Agentes e tokens do caso"):
            render_agents(case_service, ids, key=f"eval_{evaluation_id}_{case_id}")
