"""Shared Streamlit state names and presentation options."""

SELECTED_RUN_KEY = "selected_run"
NEXT_SELECTION_KEY = "next_selected_run"
WORKSPACE_PAGE_KEY = "workspace_page"
INPUT_MODE_KEY = "input_mode"
EXECUTION_ERROR_KEY = "execution_error"
NEW_RUN_DIALOG_KEY = "show_new_run_dialog"
NEW_RUN_DIALOG_SEEN_KEY = "new_run_dialog_seen"
COMPLETED_DIALOG_RUN_KEY = "completed_dialog_run"

WORKSPACE_PAGES = ("Runs", "Evaluations", "Memory")
INPUT_MODES = ("Sample scenario", "Custom batch")

LIVE_REFRESH_SECONDS = 3
IDLE_REFRESH_SECONDS = 10
