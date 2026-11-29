"""Reusable controls shared by run and incident workflows."""

import streamlit as st

from data_quality_agent.harness.model import SUGGESTED_MODELS


def select_model(*, key: str, require_choice: bool = False, disabled: bool = False) -> str:
    model_key = f"{key}_model"
    if st.session_state.get(model_key) == "Outro":
        st.session_state[model_key] = "Other"
    selected = st.selectbox(
        "OpenAI model", [*SUGGESTED_MODELS, "Other"],
        index=None if require_choice else 0, key=model_key, disabled=disabled,
    )
    if selected == "Other":
        return st.text_input("Model identifier", key=f"{key}_custom_model", disabled=disabled)
    return selected or ""
