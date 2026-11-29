# Progress log

This document tracks work actually completed on the project by milestone.
Each entry should record the date, what changed, and how it was validated;
future plans must be marked as pending, not as existing functionality.

## 2026-11-15 — Project foundation and initial simulator

### Completed

- Created the standalone `projects/agentic-data-quality/` directory, with its
  own Python and UV configuration (`pyproject.toml`, `uv.lock`, and a local
  virtual environment).
- Created the `data_quality_agent` package and a CLI to run scenarios and
  print structured JSON results.
- Implemented a deterministic pipeline simulator with synthetic order data.
  The scenario seed makes record ordering reproducible.
- Implemented checks for schema, required values, uniqueness, numeric ranges,
  allowed values, referential integrity, minimum volume, and data freshness.
- Created scenarios for healthy runs, multiple quality issues, schema changes,
  delays/low volume, and source unavailability.
- Separated pipeline-run status from Data Quality status: a pipeline can
  complete successfully and still produce quality findings; an unavailable
  source leaves quality checks marked as not run.
- Documented installation, usage, and tests in `README.md`.

### Validation

- `uv sync --extra dev` — completed.
- `uv run pytest` — 5 tests passed.
- `uv lock --check` — completed.
- `uv build` — built wheel and source distribution; confirmed definition,
  dataset, and scenario JSON files were included in the wheel.
- CLI runs of healthy and quality-issue scenarios — expected structured
  results.

### Still to do

Agents, workflows, SQLite persistence, MCP tools, and the Streamlit UI have
not yet been implemented. The next planned step is to extend the simulator
and deterministic harness before integrating agents.

## 2026-11-15 — How-it-works guide

- Created the [how the project works guide](como-funciona.md), with a diagram,
  an example, and planned phases, distinguishing what exists from what remains
  to be developed.
- Added a link to the guide in `README.md`. This was a documentation-only
  change; it did not alter simulator behavior.

## 2026-11-15 — Ingestion pipeline and agent intervention point

### Completed

- Extended the simulator into a pipeline with explicit stages: JSON
  ingestion, transformation, deterministic Data Quality checks, agent
  intervention, revalidation, and loading.
- Added `--input` for a local batch and `--database` to select the SQLite
  destination. Existing synthetic data and scenarios remain available.
- Implemented a simple transformation that normalizes `status` without
  changing the input file. Results distinguish received, transformed, and
  loaded data.
- Extracted the rules into a separate Data Quality stage. Schema validation
  also detects a column missing from a single record.
- Intentionally changed the previous behavior: quality problems now leave the
  pipeline `blocked` rather than `succeeded`.
- Created a structured incident referencing the run and failed rules. The
  intervention stage remains `pending`; no agent execution is faked.
- Implemented transactional loading of approved batches into SQLite, with
  read-back confirmation and rollback if the data do not match. Blocked
  batches are not loaded and do not change previous outputs.
- Kept ingestion and destination failures explicit rather than reporting
  recovery or loading as complete without confirmation.
- Updated the introductory guide, architecture, and run instructions to
  distinguish the current workflow from planned agent behavior.

### Validation

- `uv run --locked --extra dev pytest -q` — 20 tests passed, including
  transformation, blocking, invalid input, persistence, destination failure,
  and rollback after a read-back mismatch.
- `uv lock --check` and `uv build` — completed; modules and data included in
  the wheel.
- CLI runs with a local batch and quality-issue scenario — confirmed that only
  the approved batch was written to SQLite and the other remained blocked
  with intervention pending.

### Next phase

Integrate agents at the pending intervention point to investigate ingestion
problems and request controlled actions, such as retrying a read or
reprocessing a corrected batch. After an action, rerun affected stages and
Data Quality checks before allowing the load.

**Not yet implemented:** agents, corrective actions, revalidation after
actions, resumption, and persistence of incident context. At this point,
SQLite stores only approved data; blocked-batch context is returned in JSON.

## 2026-11-15 — Multi-agent model with sub-agents, tools, MCP, and hooks

- Corrected the agent design in the [guide](como-funciona.md) and
  [proposal](proposta-arquitetura.md): the orchestrator is no longer shown as
  one step in a sequential chain, but instead dynamically manages multiple
  sub-agents (quality, diagnosis, remediation, and review), in parallel where
  appropriate. Sub-agents communicate only with the orchestrator.
- Added the tool layer to the diagrams: local Python tools, local MCP server,
  and hooks before/after each tool and at the end of a run, with each
  sub-agent's planned tool list.
- Documentation-only change; no code changed.

## 2026-11-15 — GitHub Actions-style Streamlit UI

### Completed

- The engine now publishes progress events (`stage_started`, `stage_finished`,
  and `log`) through `run(..., on_event=...)`, in stage order. Events are also
  included in the result's `events`. Pipeline logic and statuses did not
  change.
- Unexpected input-read errors now mark the current stage as failed before
  propagating the error.
- Created the `src/data_quality_agent/ui/` module and `data-quality-ui`
  command, which listens only on `localhost`:
  - sidebar to choose a scenario, SQLite destination, and per-stage visual
    delay, and to start the run;
  - live-updating graph of the six stages and per-stage logs, with the current
    stage highlighted;
  - list of session runs, metrics, failed rules, incident, and batch data.
- Presentation logic (`view_model.py`) is separated from Streamlit and tested
  directly.
- Added the `streamlit` dependency.

### Validation

- `uv run --locked --extra dev pytest -q` — 26 tests passed, including live
  event ordering, failed-rule logs, closing a run with an input error,
  intermediate graph status, and a page test with `streamlit.testing` (two
  runs and selection changes).
- Started the server and checked it in a browser: live tracking, graph, and
  run list. Fixed a latest-run selection error caught by the page test.

### Still to do

Agent and tool steps are not yet displayed because they do not exist yet. Run
history moved to SQLite in the next milestone.

## 2026-11-15 — SQLite persistence, tools, hooks, and MCP server

### Completed

- **SQLite as the source of truth** (`persistence/`): versioned migrations
  and repositories. Each run stores the pipeline definition (versioned by
  hash), status, stages, live events, received and transformed batch, rule
  results, incident, and—only when all checks pass—the loaded batch. A run
  with an input error is marked `failed`. Existing destinations with
  `pipeline_output` are reused.
- `PipelineService` combines the simulator and persistence; the CLI and UI use
  it. UI history now comes from SQLite.
- **Read-only tools** for sub-agents, with small results and evidence
  references. They never reveal the scenario or logs that only describe the
  simulation (marked `simulation_only` and shown in the UI as `[simulator]`).
- Version-controlled **runbooks** in `src/data_quality_agent/runbooks/`,
  associated with rule types, and the `find_runbook` tool.
- **Per-agent catalog and `ToolGateway`**, with before-tool hooks (allowlist
  and call limit), after-tool hooks (size limit and untrusted-content marker),
  and auditing of all calls in `tool_calls`.
- **Single MCP server** (`data-quality-mcp --agent <name>`, stdio), which
  advertises only the agent's tools and uses the same gateway.
- `context.incident_brief`: a short initial summary for the orchestrator.
- Added the `fastmcp-slim[server]` dependency.

### Validation

- `uv run --locked --extra dev pytest -q` — 35 tests passed, including exact
  run reconstruction from SQLite, migration of an existing destination,
  absence of scenario details from tool results, gateway blocks and auditing,
  per-agent tools through MCP, and UI history in a new session.
- MCP server tested over real stdio with the `quality` agent.
- `uv lock --check` and `uv build` confirmed; runbooks are included in the
  package.

### Still to do

PydanticAI agents, actions and approvals, end-of-run hook, revalidation,
resumption, memory, and hash-based blocking of tool descriptions.

## 2026-11-15 — Two databases: local and source platform via MCP

### Completed

- The MCP server now represents the **platform of the team that produces the
  orders**, a system we do not control. It has its own SQLite database
  (`mcp/data/orders_platform.sqlite3`), bundled with the project and generated
  from `platform.sql`, which the server opens read-only (`mode=ro`). It
  contains the dataset contract, announced schema changes, source status and
  maintenance windows, source-team incidents, and customer registry. The data
  provide clues for scenarios without revealing the answer; one incident has a
  comment asking to ignore the checks, to test the guardrails.
- Added 5 MCP tools: `get_dataset_contract`, `list_schema_changes`,
  `get_source_status`, `list_upstream_incidents`, and `lookup_customers`. The
  server no longer has `--agent`: it advertises all tools, and our catalog
  determines which agent uses each one.
- The 11 tools for the local database are now **local** (in the same process).
- The catalog identifies each tool's source (`local` or `mcp`). The gateway
  became asynchronous and routes to either the local tool or MCP client, using
  the same hooks and audit.
- **MCP tool pinning** (session 03): `tools/mcp_lock.json` stores the hash of
  each reviewed tool's name, description, and parameters. A new or changed
  tool is blocked by the before-tool hook. Added the `data-quality-mcp-lock`
  command.
- Migration 2: `tool_calls.source`; MCP calls are associated with the
  investigated run.
- The pipeline definition identifies its source (`source_system`,
  `source_dataset`), returned by local tools.
- Only source free-form text (`list_schema_changes`,
  `list_upstream_incidents`) is marked untrusted. `get_run_logs` and
  `find_runbook` are no longer marked: logs are generated by our pipeline and
  runbooks are our own reviewed procedures.

### Validation

- `uv run --locked --extra dev pytest -q` — 39 tests passed, including MCP
  tools through the gateway with `mcp` audit source, platform errors, blocking
  tools with changed or unreviewed descriptions, lock matching the server,
  platform database matching `platform.sql`, and rejection of SQLite writes.
- Real stdio connection using `data-quality-mcp-lock`: all 5 tools pinned.
- `uv build`: the platform database, `platform.sql`, and lock are included in
  the package.

### Still to do

PydanticAI agents, actions and approvals (as local tools), end-of-run hook,
revalidation, resumption, and memory.

## 2026-11-15 — Separate destination: three databases

### Completed

- Approved data moved to a separate file, the `runs/warehouse.sqlite3`
  destination (`pipeline_output` table), like a data warehouse separate from
  the pipeline control system.
- The `runs/pipelines.sqlite3` control database now contains only runs, logs,
  batches, findings, incidents, and audit records. Migration 3 removes the
  `pipeline_output` table from it.
- Each run stores its destination path in `pipeline_runs.destination`;
  history, the UI, and `get_delivery_status` read delivered records from that
  path without creating the file if it does not exist.
- Added the CLI's `--warehouse` argument; by default the destination is next
  to the control database. Existing destination files continue to work.
- Databases: destination (approved data), control (history), and the
  read-only source platform via MCP.

### Validation

- `uv run --locked --extra dev pytest -q` — 41 tests passed, including checks
  that approved data exist only in the destination, the control database lacks
  `pipeline_output`, an existing destination file retains its data, and an
  older control database migrates.
- CLI run: the control database contains history and the destination contains
  the 5 approved records.

### Still to do

PydanticAI agents, actions and approvals (as local tools), end-of-run hook,
revalidation, resumption, and memory.

## 2026-11-15 — General and pipeline-specific rules

### Completed

- Rules remain local (they do not come from MCP; MCP has the source contract).
- Added the general rule library `simulator/rules/general.json`, applied to
  all pipelines: `expected-schema`, `minimum-volume`, and `freshness`. These
  check the whole batch because field-level rules depend on each pipeline.
- Pipeline definitions now have `general_rules` (adjust the threshold or
  severity, or disable a rule, always with a reason) and `rules` (pipeline-
  specific rules). `orders_daily` sets the minimum volume to 4 and freshness
  to 60 min.
- `load_pipeline` combines the adjusted general and pipeline-specific rules;
  each rule records its source and override reason, and disabled general rules
  are retained. `list_quality_rules` returns this information.
- Renamed IDs: `schema-v1` → `expected-schema`, `freshness-60m` →
  `freshness` (the threshold is no longer part of the name).

### Validation

- `uv run --locked --extra dev pytest -q` — 47 tests passed, including rule
  combination, disabling with a reason, and rejection of invalid overrides.

### Still to do

PydanticAI agents, actions and approvals (as local tools), end-of-run hook,
revalidation, resumption, and memory.

## 2026-11-15 — Module organization

### Completed

- Separated event recording and scenario data/failure preparation from the
  simulator engine.
- Separated tool auditing and persistence-return models from the run
  repository, while keeping previous imports available.
- Separated Streamlit presentation from the connection between the UI and
  service.
- Documented the organization in the README without changing pipeline flow.

### Validation

- `uv run --locked --extra dev pytest -q -p no:cacheprovider` — 47 tests
  passed, including UI, persistence, simulator, and MCP.

## 2026-11-15 — PydanticAI agents and corrections within the same incident

### Completed

- Implemented the team with an orchestrator and specialists for quality,
  diagnosis, remediation, and review. The orchestrator only delegates;
  specialist queries go through the catalog and gateway.
- MCP tools are provided to agents with their approved text descriptions and
  schemas. Added `tool_ref` audit references.
- Added structured Pydantic outputs, validation of observed references, and
  deterministic confirmation before accepting a model-proposed resolution.
  Limits apply to requests, calls, delegations, and execution time.
- Added the course's OpenAI configuration. Agents are optional in the
  frontend and CLI (`--agents`), with no credentials in version-controlled
  files.
- Migration 4: stable incidents, correction attempts, investigations, and
  agent steps. Existing incidents receive an initial association.
- The frontend accepts corrected JSON as text or file, with a reason and a
  1 MB limit. Each attempt preserves the incident and original rules, without
  reinjecting scenario failures.
- Invalid corrections keep the incident open. Only batches approved by the
  gate are delivered; the same already-loaded batch cannot be delivered again.
  Investigation/verification can be repeated if it failed.
- Affected records are marked as untrusted data. Logs and runbooks retain their
  previous handling.
- The UI displays conclusions, agent steps, and attempt history. Adjusted
  stage duration when an investigation is restarted.

### Validation

- `uv run --locked --extra dev pytest -q -p no:cacheprovider` — 64 tests
  passed. External model calls are prohibited in the suite; agent tests use
  `FunctionModel`.
- Verified descriptions/schemas received by the model, delegation, rejection
  of invented evidence and resolution without recovery, successive frontend
  corrections, original rules/destination, and migration of existing incidents.
- `uv lock --check`, module compilation, and `uv build` — completed.
  Confirmed new modules and data were included in the wheel.

### Still to do

Controlled autonomous actions, permissions and human approvals, resumption of
interrupted processes, memory, personal-data filtering, and evaluation of real
models with the larger dataset planned for later.

## 2026-11-15 — Explicit harness, automatic actions, and agents without records

### Completed

- Replaced the `agents/` package with `harness/`, organized like the exercise
  `starter/harness.py` files: one file per agent (`orchestrator.py`,
  `quality.py`, `diagnosis.py`, `remediation.py`, `reviewer.py`) with
  `INSTRUCTIONS`, `TOOLS`, and output checks, plus `specialists.py`,
  `hooks.py`, `policies.py`, `model.py`, and `team.py` (which only wires the
  components together). The catalog reads permissions from the `TOOLS` lists.
- Moved the before/after-tool hooks from the gateway to `harness/hooks.py`;
  the gateway remains the only route and audits everything.
- **Agents never receive batch records.** Removed the `get_affected_records`
  tool and `record:` references; agents work with rules, counts, row
  positions, profiles, logs, and the source platform. `lookup_customers` (MCP)
  is no longer assigned to any agent.
- Added two automatic actions for the remediation agent, with policy checked
  in code (`harness/policies.py`) and enabled per pipeline in the definition's
  `remediation` block:
  - `retry_ingestion`: only for `pipeline_failure`, if the MCP platform reports
    the source available (read by code), and within `max_automatic_retries` (2).
  - `quarantine_failed_records`: only for row-level rules and up to
    `max_quarantine_fraction` (5%); all remaining records are checked against
    every rule again.
- Each action creates a new attempt for the same incident; the team works on
  that attempt and the reviewer verifies it. Rejected actions are recorded in
  the audit as `blocked`, with the reason.
- Migration 5: `incident_actions` (with a unique index per attempt/action) and
  `quarantined_records`. The frontend shows actions and quarantined records
  for human review only.
- Dataset with 40 orders; minimum volume 30; added scenario
  `few_invalid_records.json` (2 out of 40); `late_and_low_volume.json` has 25.
  Updated runbooks to version 2.

### Validation

- `uv run --locked --extra dev pytest -q -p no:cacheprovider`: 72 tests passed.
  New tests cover retry with review, quarantine with 38 delivered and 2 held,
  rejections (source `down`, too many records, batch-level rules, second
  execution, outside an investigation), and the absence of record identifiers
  from tool results sent to the model.
- `uv lock --check`, module compilation, and `uv build`: completed.

### Quarantine persistence adjustment

- Migration 6 renames `quarantined_records` to `failed_records`, preserving
  stored rows, and adds a status (`held`, `released`, or `discarded`), initially
  `held`.
- The table remains in the `pipelines.sqlite3` control database, separate from
  the warehouse. The UI shows the status next to rows for human review.

### Approvals, resume, memory, and personal-data filter

- Migration 7 adds decision requests for releasing/discarding failed rows and
  per-pipeline memory with tool provenance and expiration.
- The UI requires different requester and decision-maker names. When applying
  a decision, code rechecks that the row is still `held`; approval does not
  write data to the warehouse. There is a confirmation checkbox, but no real
  authentication.
- Approved rule changes are limited to general volume thresholds (1–1000) and
  freshness (0–1440 min); they are versioned and affect future runs only.
- Actions persist a deterministic `execution_run_id`. The UI can resume
  interrupted actions after 10 minutes without an active session; partial runs
  reuse the same key and clear partial delivery before replay.
- Tools provide active memory to specialist context; diagnosis can store only
  concise notes linked to a successful call and with an expiration of 1–365
  days.
- The after-tool hook filters recognized email addresses, phone numbers, and
  NIFs before results reach agents.

### Still to do

Real requester/approver authentication, broad comparison of model versions,
semantic evaluation of diagnosis, support for other kinds of rule changes, and
broader validation of the personal-data filter.

## 2026-11-15 — Evaluation harness

### Completed

- Created `evaluation/` with six version-controlled cases that check pipeline
  and quality statuses, required findings, and delivered record counts.
- `data-quality-eval` runs cases without an API by default; `--agents` adds
  checks for incident status, delegated roles, actions, and final delivery.
  `--scenario` filters cases, and the JSON report can be saved.
- Each case uses isolated SQLite; `--workdir` preserves databases for
  inspection.
- Evaluation checks contracts and structured trajectories, but does not yet
  assign a semantic score to free-form diagnosis text.

### Validation

- Deterministic tests and integrated run with a scripted model — passed.

## 2026-11-15 — Data Quality Studio and observability

### Completed

- Reorganized the UI into Runs, Evaluations, and Observability, with history
  filters, function-specific tabs, and export of data/logs/reports.
- Runs accept custom JSON by upload or pasted text (up to 1 MB), without
  injecting example failures. Corrections, approvals, quarantine,
  investigations, and resume continue through existing services and policies.
- Migration 9 stores metadata for each model request, including validation
  retries, failures, and incident-attempt changes: model/provider, agent,
  reported input/output tokens, and latency. Monetary costs are not calculated.
- Added p50/p95 metrics and error/block counts, investigation history, and
  memory lookup with provenance/expiration; unknown values are not shown as
  zero usage.
- Evaluations can run in the UI, save reports in the control database, and
  preserve isolated SQLite databases per case for later log/action review.
  Reports include telemetry even if those files are not retained.

### Validation

- 97 tests passed, including exact per-request usage without duplication
  across attempts, failures with unknown tokens, approvals, corrections,
  custom batches, evaluation history, and querying runs without a final result.
- Validated in headless Edge: UI run and evaluation, metrics with a simulated
  model, real JSON upload, log search/export, and mobile viewport. Upload and
  submission were grouped in one form to prevent an early run while the file
  is still uploading.
- Compilation, lock verification, and build completed; evaluation modules and
  data confirmed in the wheel.

## 2026-11-15 — Workspace cleanup and compact UI

### Completed

- Removed history search/status/limit controls, the configuration dropdown,
  and the per-stage visual delay. Remaining configuration is directly in the
  sidebar.
- Reduced metric-card values and spacing while preserving two summary lines
  so labels remain readable.
- Added a **Clean** button with confirmation and cancel: it clears control
  data, warehouse deliveries, and evaluation case data, including cases with
  no final report. It also removes logs, telemetry, memory, and overrides.
- The UI returns to its initial state, retaining only the database path;
  examples, MCP source, and SQLite schemas are preserved. Cleanup failures are
  explicit.

### Validation

- 101 tests passed. New cases verify cleanup of all tables, saved evaluations
  and those without final reports, preservation of source and examples,
  confirmation/cancel, explicit errors, and a new run after reset.
- Headless Edge validated confirmation, cancel, cleanup, and UI restart.
  Cards measured about 70 px high with 21.6 px values, without clipping on
  desktop; the 390 px mobile viewport had no horizontal overflow.
- Compilation and build completed.

## 2026-11-15 — Fixed control database in the UI

### Completed and validated

- Removed the control-database field. The UI uses the default
  `runs\pipelines.sqlite3`, relative to the working directory; the CLI still
  allows selecting another database.
- Clean clears the same default database without using old paths saved in the
  session. Isolated tests confirmed runs, history, cleanup, and preservation of
  another database; 26 tests passed.
- In the browser, a run was stored in the default temporary databases, and
  Clean removed the run and warehouse data.

## 2026-11-15 — Automatic attempts in the same visual workflow

### Completed

- Retry/quarantine attempts no longer create additional history entries. The
  UI groups technical IDs by their persisted action relationship and keeps the
  main run selected, including when an old secondary ID was selected.
- The graph places secondary blocks after agent intervention. Chained
  attempts, including those without a final result, remain in the same
  workflow.
- Logs, agent/token details, and secondary data/metrics have expandable
  sections, collapsed by default. Observability retains totals without double
  counting.
- Actions, permissions, SQLite IDs, and deliveries were not changed. Manual
  corrections remain separate; reports/steps from a shared investigation
  remain associated with the attempt where its session began.

### Validation

- 105 tests passed, including quarantine with simulated agents, chained,
  active, and failed attempts, old selections, and telemetry separation.
- Headless Edge confirmed one history entry, inline secondary blocks,
  expand/collapse/reopen for tokens and logs, expandable secondary data, and
  token totals matching persisted totals without duplication.
- No horizontal overflow at a 390 px mobile viewport. Final verification used
  isolated temporary databases and disabled OpenAI access in that process.
- Compilation, build, and whitespace checks completed.

## 2026-11-16 — Adaptive orchestration with two specialists

### Completed

- Combined Quality and Diagnosis as Investigation, with the same query and
  memory tools; Remediation retains actions under the existing policies.
- Reviewer is no longer an agent. Code confirms recovery: success, passing
  quality, no findings, and delivered data read back identical to the approved
  batch. An already recovered attempt requires no model calls.
- Structured reports identify the decision, missing evidence, and follow-up
  question. The orchestrator routes the question to Investigation and returns
  the answer to Remediation, preserving attempt context.
- After an action without recovery, new findings require another
  investigation. Only Remediation has action tools; no approval or policy was
  relaxed.
- Delegations are sequential, repeated tasks are blocked, and no-progress
  delegations are limited to two without new evidence or attempt change, in
  addition to existing general limits. New audit IDs alone do not count as new
  evidence. Rejections are recorded in steps and logs with reasons.
- Updated evaluation for the two roles and code-verification event. Existing
  history remains readable; no destructive data migration was needed.

### Validation

- Tests with local models cover missing-evidence follow-up, deterministic
  recovery despite the model's proposed status, new failure after quarantine,
  repeat blocking, and stopping without progress.
- Package compilation and build completed; full suite had 108 tests.

## 2026-11-16 — Recovery confirmation after orchestrator returns

### Completed

- Moved final confirmation into the service, after the orchestrator response
  and before saving the session result and updating the incident/UI.
- The `confirm_recovery` hook rereads the current attempt result, including
  destination data. It rejects `resolved` without proof; if criteria are met,
  it confirms `resolved` without relying on the model's classification.
- The `verification` step follows the orchestrator response and records the
  proposed and confirmed statuses, or an explicit verification error.
- Intermediate checks still guide the adaptive cycle, but do not replace this
  final confirmation. Already recovered attempts keep the no-model-call
  shortcut and use the same exit hook.

### Validation

- Local tests confirm step ordering, rejection of false resolutions, and
  detection of lost delivery between the orchestrator response and
  confirmation.
- 42 related tests passed (agents, evaluation, UI, and actions), without real
  OpenAI calls. Compilation and whitespace checks completed.

## 2026-11-28 — Evaluation, resume, and preparation for an independent repository

### Completed

- Memory notes can be invalidated by a person in the UI or by Investigation,
  with an evidence reference from the current attempt. They are excluded from
  future queries, but history retains the decision and reason; there is no
  automatic semantic validation of the contradiction and no UI authentication.

- Investigation reports classify observed causes and uncertainty types with
  typed codes. Evaluation connects cited tools to audited calls and checks
  causes, evidence, uncertainty, and action requests, including blocked
  actions.
- The six cases are split into `development` and `held_out`; the CLI can run
  each set separately. Evaluation uses deterministic expectations rather than
  an LLM as judge of free-form text.
- Resume uses reconstructed context; a session without an associated action
  restarts. Added tests for checkpoints and recovery after a persisted effect.
- Retry and quarantine are scheduled in the background; the logical session
  waits and resumes with the persisted result. The limit is three actions per
  session, and accumulated quarantine stays within the initial batch fraction.
  The queue is local to the process; after restart, resume is manual and uses
  the same key.
- Local approval is explicitly documented as self-reported, without
  authentication or value as access control.
- Configured Ruff for local style and static-error checks. No GitHub workflow
  was created for this project.
- Updated the architecture proposal to distinguish the target, implemented
  status, and pending work.

### Still to do

Real authentication (only if the scope stops being strictly local), durable
restoration of full team state, broader model comparison, and evaluation of
free-form diagnosis quality.

### Validation

- `uv sync --locked --extra dev`, `ruff check src tests`, all 113 `pytest`
  tests, and `uv build` passed on Python 3.14.6.

## Future entries

Add a new dated section when a milestone is completed. Update this file and
the relevant commands in `README.md` at that time.
