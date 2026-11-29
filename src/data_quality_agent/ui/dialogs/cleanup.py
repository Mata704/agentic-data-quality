"""Workspace cleanup confirmation dialog."""

import sqlite3

import streamlit as st

from data_quality_agent.service import PipelineService
from data_quality_agent.ui.constants import (
    EXECUTION_ERROR_KEY,
    NEW_RUN_DIALOG_SEEN_KEY,
    WORKSPACE_PAGE_KEY,
)


def _clean_workspace() -> None:
    page = st.session_state.get(WORKSPACE_PAGE_KEY, "Runs")
    try:
        PipelineService().clean()
    except (OSError, ValueError, sqlite3.Error) as error:
        st.session_state[EXECUTION_ERROR_KEY] = (
            f"Cleanup could not be completed; some data may already have been deleted: {error}"
        )
        return
    st.session_state.clear()
    st.session_state[WORKSPACE_PAGE_KEY] = page
    st.session_state[NEW_RUN_DIALOG_SEEN_KEY] = True


@st.dialog("Clean up data", width="small", dismissible=False)
def confirm_clean_dialog() -> None:
    st.warning(
        "This cleanup cannot be undone. It deletes data, logs, memory, approvals, and reports "
        "from the control database, the warehouse, and all evaluations in the same folder. "
        "Proceed only when no runs are in progress."
    )
    st.caption("Scenarios, sample batches, and the MCP source are not changed.")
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
        if st.button("Cancel", key="cancel_clean_workspace", width="stretch", disabled=cleaning):
            st.session_state.pop("confirm_clean", None)
            st.rerun()
    with confirm:
        if st.button(
            "Confirm cleanup", key="confirm_clean_workspace", type="primary", width="stretch",
            disabled=cleaning, icon=":material/progress_activity:" if cleaning else None,
        ):
            st.session_state["cleanup_in_progress"] = True
            st.rerun()
    if cleaning:
        _clean_workspace()
        if "confirm_clean" in st.session_state:
            st.session_state.pop("cleanup_in_progress", None)
            st.session_state["clean_dialog_error"] = st.session_state.pop(EXECUTION_ERROR_KEY)
        st.rerun()
