"""Application shell, navigation and screen routing."""

import sqlite3

import streamlit as st

from data_quality_agent.service import PipelineService
from data_quality_agent.ui.constants import (
    EXECUTION_ERROR_KEY,
    INPUT_MODE_KEY,
    WORKSPACE_PAGE_KEY,
    WORKSPACE_PAGES,
)
from data_quality_agent.ui.dialogs.cleanup import confirm_clean_dialog
from data_quality_agent.ui.screens.memory import render_memory
from data_quality_agent.ui.screens.runs import render_runs
from data_quality_agent.ui.presentation.styles import apply_theme
from data_quality_agent.ui.evaluations import render_evaluations


def main() -> None:
    st.set_page_config(page_title="Data Quality Studio", page_icon="🧪", layout="wide")
    apply_theme()
    with st.sidebar:
        st.markdown('<div class="studio-label">Data Quality</div>', unsafe_allow_html=True)
        st.title("Studio")
        legacy_pages = {
            "Execuções": "Runs", "Avaliação": "Evaluations", "Memória": "Memory",
            "Observabilidade": "Runs",
        }
        saved_page = st.session_state.get(WORKSPACE_PAGE_KEY)
        if saved_page in legacy_pages:
            st.session_state[WORKSPACE_PAGE_KEY] = legacy_pages[saved_page]
        legacy_modes = {"Cenário de exemplo": "Sample scenario", "Lote próprio": "Custom batch"}
        saved_mode = st.session_state.get(INPUT_MODE_KEY)
        if saved_mode in legacy_modes:
            st.session_state[INPUT_MODE_KEY] = legacy_modes[saved_mode]
        page = st.radio(
            "Workspace", WORKSPACE_PAGES, key=WORKSPACE_PAGE_KEY,
        )
        st.divider()
        st.caption("Incidents are investigated automatically by agents (OpenAI).")
        st.caption("Input/output tokens and models used. No monetary costs are shown.")
        if st.button("Clean up", key="clean_workspace", width="stretch"):
            st.session_state["confirm_clean"] = True
    if st.session_state.get("confirm_clean"):
        confirm_clean_dialog()
    st.title("Data Quality Studio")
    st.caption("Follow every step from data processing through investigation to verified delivery.")
    if EXECUTION_ERROR_KEY in st.session_state:
        st.error(st.session_state.pop(EXECUTION_ERROR_KEY))
    try:
        service = PipelineService()
    except (OSError, ValueError, sqlite3.Error) as error:
        st.error(f"Could not open the control database: {error}")
        return
    if page == "Evaluations":
        render_evaluations(service)
    elif page == "Memory":
        render_memory(service)
    else:
        render_runs(service)
