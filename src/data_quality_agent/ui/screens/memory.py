"""Memory screen with shared notes and invalidation controls."""

from datetime import datetime, timezone

import streamlit as st

from data_quality_agent.constants import MAX_MEMORY_CONTENT_LENGTH
from data_quality_agent.harness.policies import PolicyDenied
from data_quality_agent.persistence.memory import MemoryRepository
from data_quality_agent.service import PipelineService


def render_memory(service: PipelineService) -> None:
    st.header("Memory")
    st.caption(
        "This area brings together memory from all pipelines. Notes are shared across runs "
        "of the same pipeline, saved automatically for 30 days, and used only as context. "
        "Anyone can invalidate a note with a reason; the supplied name is not authenticated."
    )
    scope = st.selectbox(
        "Notes", ["Active", "All (including expired and invalidated)"], key="memory_scope",
    )
    repository = MemoryRepository(service.database)
    memories = repository.list_all(active_only=scope == "Active")
    if not memories:
        st.info("There are no notes in this scope.")
    else:
        st.dataframe([
            {
                "Pipeline": memory.pipeline_id, "ID": memory.memory_id,
                "Note": memory.content, "Source": memory.source_ref,
                "Author": memory.created_by,
                "Created (UTC)": memory.created_at.isoformat(), "Valid until (UTC)": memory.valid_until.isoformat(),
                "Status": (
                    "Invalidated" if memory.invalidated_at else
                    "Expired" if memory.valid_until <= datetime.now(timezone.utc) else "Active"
                ),
                "Invalidated by": memory.invalidated_by or "",
                "Type": memory.invalidated_by_type or "",
                "Reason": memory.invalidation_reason or "",
                "Invalidation evidence": memory.invalidation_source_ref or "",
                "Invalidation run": memory.invalidation_run_id or "",
                "Invalidated (UTC)": memory.invalidated_at.isoformat() if memory.invalidated_at else "",
            } for memory in memories
        ], hide_index=True, width="stretch")
        for memory in memories:
            if memory.invalidated_at is not None:
                continue
            with st.expander(f"Invalidate note {memory.memory_id}"):
                with st.form(f"invalidate_memory_{memory.memory_id}"):
                    author = st.text_input("Name", max_chars=100, key=f"memory_author_{memory.memory_id}")
                    reason = st.text_area(
                        "Reason", max_chars=MAX_MEMORY_CONTENT_LENGTH, key=f"memory_reason_{memory.memory_id}",
                    )
                    if st.form_submit_button("Invalidate note", key=f"submit_memory_{memory.memory_id}"):
                        try:
                            repository.invalidate_by_user(
                                memory.memory_id, pipeline_id=memory.pipeline_id,
                                reason=reason, invalidated_by=author,
                            )
                        except (PolicyDenied, ValueError) as error:
                            st.error(str(error))
                        else:
                            st.rerun()
