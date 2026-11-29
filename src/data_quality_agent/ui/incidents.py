"""Incident history, agent reports and user-submitted batch corrections."""

import json

import streamlit as st

from data_quality_agent.harness.model import configured_model
from data_quality_agent.harness.team import AgentExecutionError
from data_quality_agent.corrections import MAX_BATCH_BYTES
from data_quality_agent.harness.policies import PolicyDenied
from data_quality_agent.service import PipelineService
from data_quality_agent.simulator.events import EventListener
from data_quality_agent.simulator.models import PipelineEvent, PipelineRun, PipelineStatus, RuleKind
from data_quality_agent.ui.constants import NEXT_SELECTION_KEY
from data_quality_agent.ui.forms import select_model
from data_quality_agent.ui.presentation.runs import render_live
from data_quality_agent.ui.view_model import RunTracker


def _progress(
    service: PipelineService, label: str, events: list[PipelineEvent] | None = None,
) -> EventListener:
    placeholder = st.empty()
    tracker = RunTracker.from_events(events) if events is not None else RunTracker()

    def on_event(event: PipelineEvent) -> None:
        tracker.apply(event)
        render_live(placeholder, tracker, label, service=service)

    return on_event


def _render_actions(service: PipelineService, incident_id: str) -> None:
    actions = service.actions.list_actions(incident_id)
    if not actions:
        return
    st.markdown("#### Automatic actions")
    st.caption("Requested by the remediation agent and allowed by the pipeline policy (enforced in code).")
    st.dataframe(
        [
            {"Action": action.action, "Status": action.status, "Source run": action.source_run_id,
             "New attempt": action.result_run_id or "", "Requested by": action.requested_by,
             "Details": action.detail}
            for action in actions
        ],
        hide_index=True, width="stretch",
    )
    resumable = [
        action for action in actions
        if action.status == "running" and not service.is_action_in_flight(action.action_id)
    ]
    if resumable:
        if st.button("Resume interrupted actions", key=f"recover_actions_{incident_id}"):
            try:
                recovered = service.recover_interrupted_actions(incident_id)
            except (PolicyDenied, ValueError, OSError) as error:
                st.error(str(error))
            else:
                if recovered:
                    workflow = service.incidents.get_for_run(recovered[-1]["run_id"])
                    if workflow is not None:
                        st.session_state[NEXT_SELECTION_KEY] = workflow.latest_run_id
                st.rerun()
    elif any(action.status == "running" for action in actions):
        st.info("The action is in progress. The team will continue the analysis when the result is available.")
    held = service.actions.list_failed_records(incident_id)
    if held:
        with st.expander(f"Failed records ({len(held)}) — control SQLite; not sent to agents"):
            st.dataframe(
                [
                    {"Status": item.status, "Run": item.source_run_id, "Position": item.position,
                     "Failed rules": ", ".join(item.rule_ids), **item.record}
                    for item in held
                ],
                hide_index=True, width="stretch",
            )
            st.caption("Releasing or discarding only changes the classification in this table; it does not load data into the warehouse.")
            for item in (record for record in held if record.status == "held"):
                with st.form(f"request_failed_record_{incident_id}_{item.source_run_id}_{item.position}"):
                    target = st.selectbox(
                        f"Decision for position {item.position}",
                        ("released", "discarded"),
                        format_func=lambda value: "Release for review" if value == "released" else "Discard",
                    )
                    requester = st.text_input(
                        "Requester", key=f"requester_{incident_id}_{item.source_run_id}_{item.position}",
                    )
                    reason = st.text_input(
                        "Reason", key=f"request_reason_{incident_id}_{item.source_run_id}_{item.position}",
                    )
                    attested = st.checkbox(
                        "I confirm that I am authenticated",
                        help="The application does not verify credentials; this checkbox only records your confirmation.",
                        key=f"request_attested_{incident_id}_{item.source_run_id}_{item.position}",
                    )
                    if st.form_submit_button("Request approval"):
                        try:
                            service.approvals.request(
                                source_run_id=item.source_run_id, position=item.position,
                                target_status=target, reason=reason, requested_by=requester,
                                identity_attested=attested,
                            )
                        except (PolicyDenied, ValueError) as error:
                            st.error(str(error))
                        else:
                            st.rerun()

    requests = service.approvals.list_for_incident(incident_id)
    if requests:
        st.dataframe(
            [
                {"Request": request.approval_id, "Position": request.position,
                 "Target": request.target_status, "Status": request.status,
                 "Requester": request.requested_by, "Requester confirmed": request.requester_attested,
                 "Decision maker": request.decided_by or "", "Decision maker confirmed": request.decider_attested,
                 "Reason": request.reason}
                for request in requests
            ],
            hide_index=True, width="stretch",
        )
    pending = [request for request in requests if request.status == "pending"]
    if pending:
        st.markdown("##### Approval requests")
        for request in pending:
            st.write(
                f"Position {request.position}: {request.target_status} — {request.reason} "
                f"(requested by {request.requested_by})"
            )
            with st.form(f"decide_approval_{request.approval_id}"):
                decider = st.text_input("Approver", key=f"decider_{request.approval_id}")
                attested = st.checkbox(
                    "I confirm that I am authenticated",
                    help="The application does not verify credentials; this checkbox only records your confirmation.",
                    key=f"decider_attested_{request.approval_id}",
                )
                approve = st.form_submit_button("Approve and execute")
                reject = st.form_submit_button("Reject")
                if approve or reject:
                    try:
                        if approve:
                            service.approvals.approve(
                                request.approval_id, decided_by=decider, identity_attested=attested,
                            )
                        else:
                            service.approvals.reject(
                                request.approval_id, decided_by=decider, identity_attested=attested,
                            )
                    except (PolicyDenied, ValueError) as error:
                        st.error(str(error))
                    else:
                        st.rerun()


def _render_rule_approvals(service: PipelineService, incident_id: str, pipeline_id: str) -> None:
    pipeline = service.current_pipeline(pipeline_id)
    options = [
        rule for rule in pipeline.rules
        if (rule.kind == RuleKind.MIN_ROWS and rule.minimum_count is not None)
        or (rule.kind == RuleKind.FRESHNESS and rule.maximum_delay_minutes is not None)
    ]
    if options:
        st.markdown("#### Request a rule change")
        st.caption(
            "Once approved, the threshold applies to new runs; previous attempts retain their original rules. "
            "Repeating the investigation does not rerun the batch."
        )
        rule_id = st.selectbox(
            "Rule", [rule.rule_id for rule in options], key=f"rule_choice_{incident_id}",
            format_func=lambda value: next(f"{rule.name} ({value})" for rule in options if rule.rule_id == value),
        )
        rule = next(rule for rule in options if rule.rule_id == rule_id)
        attribute = "minimum_count" if rule.kind == RuleKind.MIN_ROWS else "maximum_delay_minutes"
        current_value = int(getattr(rule, attribute))
        minimum, maximum = (1, 1000) if attribute == "minimum_count" else (0, 1440)
        with st.form(f"rule_change_request_{incident_id}"):
            proposed = st.number_input(
                "New threshold", min_value=minimum, max_value=maximum, value=current_value, step=1,
                key=f"rule_value_{incident_id}_{rule_id}_{current_value}",
            )
            requester = st.text_input("Requester", key=f"rule_requester_{incident_id}")
            reason = st.text_input("Reason", key=f"rule_reason_{incident_id}")
            attested = st.checkbox(
                "I confirm that I am authenticated",
                help="The application does not verify credentials; this checkbox only records your confirmation.",
                key=f"rule_request_attested_{incident_id}",
            )
            if st.form_submit_button("Request approval for change"):
                try:
                    service.rule_changes.request(
                        incident_id=incident_id, pipeline=pipeline, rule_id=rule.rule_id,
                        attribute=attribute, proposed_value=int(proposed), reason=reason,
                        requested_by=requester, identity_attested=attested,
                    )
                except (PolicyDenied, ValueError) as error:
                    st.error(str(error))
                else:
                    st.rerun()

    requests = service.rule_changes.list_for_incident(incident_id)
    if requests:
        st.dataframe(
            [
                {"Request": request.approval_id, "Rule": request.rule_id, "Attribute": request.attribute,
                 "Previous": request.previous_value, "Proposed": request.proposed_value, "Status": request.status,
                 "Requester": request.requested_by, "Requester confirmed": request.requester_attested,
                 "Decision maker": request.decided_by or "", "Decision maker confirmed": request.decider_attested,
                 "Reason": request.reason}
                for request in requests
            ],
            hide_index=True, width="stretch",
        )
    pending = [request for request in requests if request.status == "pending"]
    if pending:
        st.markdown("##### Pending change requests")
        for request in pending:
            st.write(
                f"{request.rule_id}.{request.attribute}: {request.previous_value} → "
                f"{request.proposed_value} — {request.reason} (requested by {request.requested_by})"
            )
            with st.form(f"decide_rule_change_{request.approval_id}"):
                decider = st.text_input("Approver", key=f"rule_decider_{request.approval_id}")
                attested = st.checkbox(
                    "I confirm that I am authenticated",
                    help="The application does not verify credentials; this checkbox only records your confirmation.",
                    key=f"rule_decider_attested_{request.approval_id}",
                )
                approve = st.form_submit_button("Approve change")
                reject = st.form_submit_button("Reject change")
                if approve or reject:
                    try:
                        if approve:
                            service.rule_changes.approve(
                                request.approval_id, pipeline=service.current_pipeline(request.pipeline_id),
                                decided_by=decider, identity_attested=attested,
                            )
                        else:
                            service.rule_changes.reject(
                                request.approval_id, decided_by=decider, identity_attested=attested,
                            )
                    except (PolicyDenied, ValueError) as error:
                        st.error(str(error))
                    else:
                        st.rerun()


def _rule_threshold_changes_since_run(service: PipelineService, result: PipelineRun) -> list[str]:
    summary = service.runs.get_summary(result.run_id)
    if summary is None:
        return []
    historical = service.runs.get_pipeline(result.pipeline_id, summary.pipeline_version)
    if historical is None:
        return []
    active = service.current_pipeline(result.pipeline_id)
    historical_rules = {rule.rule_id: rule for rule in historical.rules}
    changes: list[str] = []
    for rule in active.rules:
        previous = historical_rules.get(rule.rule_id)
        if previous is None:
            continue
        for attribute in ("minimum_count", "maximum_delay_minutes"):
            old_value = getattr(previous, attribute)
            new_value = getattr(rule, attribute)
            if old_value != new_value:
                changes.append(f"{rule.name} ({rule.rule_id}): {old_value} → {new_value}")
    return changes


def render_incident(service: PipelineService, result: PipelineRun) -> None:
    incident = service.incidents.get_for_run(result.run_id)
    if incident is None:
        return
    st.markdown("#### Remediation center")
    st.caption(f"Incident `{incident.incident_id}` · status `{incident.status}`")
    st.caption(
        "Correct the batch, monitor the investigation, or review approval requests. "
        "The requester and decision maker must be different; checkbox confirmation does not authenticate identities."
    )
    needs_correction = incident.status in {"awaiting_correction", "unresolved"}
    if needs_correction:
        st.info("The investigation is complete. A manual batch correction is required to start a new attempt.")
    attempts = service.incidents.list_attempts(incident.incident_id)
    with st.expander(f"Incident attempts ({len(attempts)})"):
        st.dataframe(
            [
                {"Run": attempt.run_id, "Result": attempt.status,
                 "Quality": attempt.quality_status.value, "Records": attempt.record_count}
                for attempt in attempts
            ],
            hide_index=True, width="stretch",
        )
    with st.expander("Automatic actions, quarantine, and record approvals"):
        if not service.actions.list_actions(incident.incident_id):
            st.info("There are no actions yet. Only the remediation agent can request them, subject to the policy enforced in code.")
        _render_actions(service, incident.incident_id)
    with st.expander("Rule changes and approvals"):
        _render_rule_approvals(service, incident.incident_id, result.pipeline_id)
    latest = service.runs.get_run(incident.latest_run_id)
    if latest is None:
        st.info("The latest attempt is being processed.")
        return
    changed_thresholds = _rule_threshold_changes_since_run(service, latest)
    if changed_thresholds:
        st.warning(
            "This attempt used previous thresholds: " + "; ".join(changed_thresholds) + ". "
            "Starting or repeating the investigation analyzes saved results and does not re-evaluate the batch. "
            "To apply approved thresholds, start a new pipeline run; it will be recorded as a separate run."
        )

    completed_action_session = service.incidents.waiting_session_for_result(incident.incident_id, latest.run_id)
    sessions = [
        session for attempt in attempts for session in service.incidents.list_sessions(attempt.run_id)
    ]
    retained_model = (
        service.incidents.session_model(completed_action_session) if completed_action_session else
        sessions[-1].selected_model if sessions and sessions[-1].error ==
        "Investigation interrupted; explicitly resumed by an operator." else None
    )
    busy = incident.status in ("investigating", "correcting", "waiting_for_action")
    if incident.status == "resolved":
        st.success("Incident resolved: the batch passed the rules and loading was verified.")
        return

    with st.expander("Start or repeat investigation", expanded=False):
        if retained_model:
            st.caption(f"Model selected for the resumed investigation: `{retained_model.removeprefix('openai:')}`")
            model_name = retained_model.removeprefix("openai:")
        else:
            model_name = select_model(
                key=f"incident_{incident.incident_id}",
                require_choice=completed_action_session is not None or (
                    bool(sessions) and sessions[-1].error ==
                    "Investigation interrupted; explicitly resumed by an operator."
                ),
            )
        if (
            incident.status == "waiting_for_action" and completed_action_session is not None
            and not any(service.is_action_in_flight(action.action_id)
                        for action in service.actions.list_actions(incident.incident_id))
        ):
            if st.button("Resume analysis after action completes", key=f"resume_result_{incident.incident_id}"):
                try:
                    service.analyze(latest.run_id, configured_model(model_name))
                except (AgentExecutionError, OSError, ValueError) as error:
                    st.error(str(error))
                else:
                    st.rerun()

        if incident.status == "investigating" and any(
            session.status == "running"
            for attempt in attempts
            for session in service.incidents.list_sessions(attempt.run_id)
        ):
            if st.button("Resume interrupted investigation", key=f"recover_session_{incident.incident_id}"):
                try:
                    service.recover_stale_investigation(incident.incident_id)
                except PolicyDenied as error:
                    st.error(str(error))
                else:
                    st.rerun()

        if st.button("Start or repeat investigation", disabled=busy, key=f"analyze_{incident.incident_id}"):
            try:
                service.analyze(
                    latest.run_id, configured_model(model_name),
                    on_event=_progress(service, "Incident investigation", latest.events),
                )
            except AgentExecutionError as error:
                st.session_state["execution_error"] = str(error)
            except (OSError, ValueError) as error:
                st.error(str(error))
                return
            current = service.incidents.get_for_run(latest.run_id)
            st.session_state[NEXT_SELECTION_KEY] = current.latest_run_id if current else latest.run_id
            st.rerun()

    if latest.pipeline_status == PipelineStatus.SUCCEEDED:
        st.info("The batch has already been loaded. Repeat only the investigation or verification; delivery will not be duplicated.")
        return
    if busy:
        st.info("Wait for the current operation to finish before submitting another correction.")
        return

    with st.expander("Submit a manual correction", expanded=needs_correction):
        st.caption(
            "A new attempt preserves the history and original rules. "
            "Synthetic scenario faults are not injected again. Limit: 1 MB."
        )
        with st.form(f"correction_{incident.incident_id}_{latest.run_id}"):
            uploaded = st.file_uploader("Corrected JSON file (optional)", type=["json"])
            payload = st.text_area(
                "Corrected batch (JSON)",
                value=json.dumps(latest.input_records, indent=2, ensure_ascii=False), height=240,
                key=f"corrected_batch_{latest.run_id}",
            )
            reason = st.text_input("Correction reason", key=f"correction_reason_{latest.run_id}")
            submitted = st.form_submit_button("Validate and reprocess correction", type="primary")
    if not submitted:
        return
    try:
        if uploaded is not None:
            if uploaded.size > MAX_BATCH_BYTES:
                raise ValueError("The corrected batch exceeds the 1 MB limit.")
            payload = uploaded.getvalue().decode("utf-8-sig")
        corrected = service.correct(
            latest.run_id, payload, reason,
            agent_model=configured_model(model_name),
            on_event=_progress(service, "Incident correction"),
        )
    except AgentExecutionError as error:
        st.session_state["execution_error"] = str(error)
        st.session_state[NEXT_SELECTION_KEY] = error.run_id
    except (OSError, ValueError) as error:
        st.error(f"The correction did not finish: {error}")
        return
    else:
        st.session_state[NEXT_SELECTION_KEY] = corrected.run_id
    st.rerun()
