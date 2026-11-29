# Local Agent-Based Data Quality System

An independent project with a local **data ingestion** simulator. It accepts a
JSON batch, transforms the records, runs deterministic data quality checks, and
loads only approved data into a SQLite destination. Agents intervene at the
pipeline decision point, rather than merely discussing the run after it ends.

## Status and limitations

The simulator, persistence, agents, local/MCP tools, memory, local approvals,
UI, and structured evaluation of agents and models are implemented. Structured
evaluation does not assess the full semantics of free-form text, and resuming
does not restore all volatile team state. See the [progress log](progresso.md)
for milestone status and the [architecture proposal](architecture-proposal.md)
to distinguish the target design from the current implementation.

This is a local academic project using synthetic data. Requester/approver names
and the checkbox are self-reported: **they do not authenticate identities or
provide access control**. Do not connect this project to production actions,
data, or users.

## Setup

This project is self-contained and this directory can be the root of its own
repository. You need Python 3.10 or later and
[uv](https://docs.astral.sh/uv/getting-started/installation/). An OpenAI API key
is needed to investigate incidents or evaluate agents. Run the following
commands from this directory.

1. Install the project dependencies:

```powershell
uv sync --locked --extra dev
```

2. Create the local configuration file from the example:

```powershell
Copy-Item .env_example .env
```

On macOS/Linux, use `cp .env_example .env`.
Open `.env` and set `OPENAI_API_KEY` to your key. Do not put the key in
`.env_example` or commit `.env`. Choose the model in the UI or on the command
line, not in the environment file.

3. Start the UI, or use the simulator CLI as an alternative:

```powershell
uv run --locked data-quality-ui
uv run --locked data-quality-sim
```

`data-quality-ui` starts the application UI. `data-quality-sim` is an
alternative CLI for running simulations; it is not a backend service required
by the UI.

The control database is created and migrated automatically. The warehouse
database is created on the first approved load. The bundled MCP source database
at `src/data_quality_agent/mcp/data/orders_platform.sqlite3` must be retained;
it contains the synthetic source platform data required by the project.
Run history and memory start empty.

### Copying the project into another repository

- Copy the project files, including hidden files `.gitignore`, `.env_example`,
  and `.streamlit/config.toml`. Keep
  `src/data_quality_agent/mcp/data/orders_platform.sqlite3`; it is the bundled
  synthetic MCP source database required by the application.
- Do not copy `.env`, `.venv`, `runs`, `dist`, or cache directories. These are
  local or generated files. Reinstall dependencies and create a new `.env` in
  the destination.
- Before publishing, use `git status --short` to check that you are not
  including credentials or local data. The project's `.gitignore` protects
  these files, but cannot remove secrets already added to Git history.

The project has its own `pyproject.toml` and `uv.lock` and does not depend on
the other packages in this repository.

## Code layout

- `service.py` exposes the class-based `PipelineService` facade used by the
  CLI, UI, and evaluations. It owns pipeline execution, corrections, workspace
  cleanup, and repository initialization.
- `services/actions.py` contains `ActionService` for retry, quarantine,
  background execution, and interrupted-action recovery.
  `services/investigation.py` contains `InvestigationService` for agent
  investigations and checkpoint reconstruction. The facade composes these
  services; no Streamlit code is imported by the backend.
- `constants.py` defines shared workspace paths, execution limits, and memory
  defaults. Existing database and destination imports remain available.
- `simulator/engine.py` coordinates runs; `input_data.py` handles batches and
  simulated failures, and `events.py` records stage progress.
- `persistence/repository.py` manages run history; `persistence/audit.py`
  manages tool auditing, and `models.py` defines the models returned by
  repositories.
- `tools/` contains local tools, the MCP client, and the gateway; `mcp/`
  contains the server and simulated source platform.
- `harness/` is the **agent harness**, organized like the course exercises
  (`starter/harness.py`): one file per agent with instructions (`INSTRUCTIONS`),
  tools (`TOOLS`), and code-based output checks. `specialists.py` defines the
  shared report format, `hooks.py` the before/after-tool hooks, `policies.py`
  when an automatic action may run, `model.py` the model and limits, and
  `team.py` coordinates the components. `evidence.py` selects current-attempt
  evidence and compares tool results, while `memory.py` contains the
  `IncidentMemoryWriter` responsible for storing concise incident context.
- `tools/actions.py` exposes the two automatic actions, while
  `persistence/actions.py` stores actions and quarantined records.
- `persistence/incidents.py` associates attempts with the same incident and
  stores agent investigations.
- `evaluation/runner.py` runs versioned acceptance cases;
  `evaluation/checks.py` checks agent trajectories and collects diagnostics.
- `ui/app.py` is the Streamlit entry point. `ui/screens/` contains the workspace,
  Runs, and Memory pages; `ui/dialogs/` contains new-run and cleanup dialogs;
  `ui/presentation/` contains styling, graphs, activity, and result rendering.
  `ui/forms.py` provides the shared model selector, `ui/constants.py` owns
  shared widget state and refresh intervals, and `ui/view_model.py` prepares
  states and metrics. `ui/components.py` preserves the existing component
  imports through explicit re-exports.

Backend use cases remain services implemented as classes. Streamlit functions
only collect input, call those services, and render persisted results. This
organization does not change pipeline policies, database schemas, CLI commands,
or the public `PipelineService` method signatures.

Internal screens deliberately do not use a directory named `pages` beside
`ui/app.py`: Streamlit reserves that name for automatic multipage navigation.
The application's navigation remains Runs, Evaluations, and Memory.

## Run the simulator

```powershell
uv run --locked data-quality-sim
uv run --locked data-quality-sim --scenario .\src\data_quality_agent\simulator\scenarios\quality_issues.json
uv run --locked data-quality-sim --scenario .\src\data_quality_agent\simulator\scenarios\source_unavailable.json
```

Without `--input`, the simulator uses the synthetic data bundled with the
package. To provide a local JSON file and choose where to write the databases:

```powershell
uv run --locked data-quality-sim --input .\src\data_quality_agent\simulator\datasets\orders.json --database .\runs\pipelines.sqlite3 --warehouse .\runs\warehouse.sqlite3
```

`--database` selects the control database (run history), and `--warehouse`
selects the destination for approved data. Without `--warehouse`, the
destination is placed next to the control database.

The input file must be a JSON list of objects with the columns `order_id`,
`customer_id`, `amount`, and `status`. The demonstration pipeline receives
about 40 orders per day and requires at least 30 records, allowed values, and
reference customers as defined in its
[rule configuration](src/data_quality_agent/simulator/definitions/orders_daily.json).
Use only synthetic data at this stage.

## Pipeline stages

1. **Ingestion:** read the JSON batch and apply the scenario's simulated
   failures.
2. **Transformation:** trim surrounding whitespace and normalize `status` to
   lowercase, preserving the original input in the result.
3. **Data Quality:** run explicit checks for schema, nulls, duplicates, ranges,
   allowed values, references, volume, and delay (see "Quality rules" below).
4. **Agent intervention:** if problems are found, block delivery and create an
   incident. When agents are enabled, the service investigates the persisted
   context; otherwise, it waits for an investigation or a corrected batch.
5. **Revalidation:** after a correction or authorized action, the new attempt
   runs the same deterministic quality checks again.
6. **Load:** only after Data Quality passes, write to the destination's
   `pipeline_output` table (`runs\warehouse.sqlite3`) and read the records back
   to confirm the effect.

The default destination is `runs\warehouse.sqlite3`, relative to the working
directory. Each run has its own `run_id`, and previous batches are preserved.
The data and findings are reproducible with the same inputs, rules, and
scenario, but each run receives a new ID. The seed affects only the ordering
of bundled demonstration data; input files retain their order.

### Quality rules

The rules are local to this project; they do not come from MCP. The source platform has the
dataset **contract** (what the source promises to send); the rules express what
our pipeline requires, and the two may differ.

- **General rules**
  ([rules/general.json](src/data_quality_agent/simulator/rules/general.json)):
  apply to every pipeline and check the whole batch: `expected-schema`,
  `minimum-volume` (minimum 1), and `freshness` (120 min).
- **Pipeline-specific overrides:** a pipeline can change a general rule's
  threshold or severity, or disable it (`"enabled": false`), always with a
  `reason`. `orders_daily` requires at least 4 records and a maximum delay of
  60 min.
- **Pipeline-specific rules:** field-level checks (nulls, duplicates, ranges,
  allowed values, and references) depend on each pipeline's columns and appear
  only in its definition.

When a pipeline is loaded, its adjusted general rules and its own rules are
combined into one list. Each rule records its source (`general` or `pipeline`)
and the reason for any override. This list is stored with each run and returned
by `list_quality_rules`. Overrides for nonexistent rules, thresholds that do
not apply to a rule, or pipeline-specific rules using a general-rule ID produce
an error.

### Results and failures

- `pipeline_status`: `succeeded` only after a confirmed load, `blocked` when
  quality checks fail, or `failed` for execution failures.
- `quality_status`: `pass`, `fail`, or `not_run`.
- `stages`: status of each stage, including agent intervention.
- `input_records`: received batch, including simulated failures.
- `records`: transformed batch, including evidence of problems.
- `output_records`: records actually loaded and verified.
- `incident`: snapshot of the incident detected in this attempt.
- `events`: progress events and stage logs, in the order they occurred.

Blocked batches are not written to SQLite, do not delete previous batches, and
are not given fictitious automatic corrections. A source failure prevents Data
Quality checks from running; a destination failure is not reported as success.
Missing input files, malformed JSON, or invalid structures produce explicit
errors rather than falling back to demonstration data.

The CLI returns exit code 0 when the simulation completes, even if the scenario
ends in a block or failure. Check `pipeline_status` in the JSON. Exit code 2
indicates invalid arguments, invalid input/configuration, or an
agent-investigation failure.

Automatic actions rerun the gate in a new attempt of the same incident. The
project can also resume interrupted actions with the same execution key,
request human approval for decisions about failed records, and store short-term
memory with evidence and an expiration.

## PydanticAI agents

Agents read `OPENAI_API_KEY` from the environment or a local `.env` file (in
the project or repository). Choose the model in the UI or with `--model` on
the CLI; `OPENAI_MODEL` is no longer used. The default model is `gpt-6-luna`;
suggested alternatives are `gpt-4.1-mini` and `gpt-6.2-sol` (more capable).
Luna is the economical option for focused tasks. You can also specify another
OpenAI model ID. Availability depends on your account, and costs depend on
tokens consumed; see [current OpenAI API pricing](https://developers.openai.com/api/docs/pricing).
Never put a key in version-controlled files.

```powershell
uv run --locked data-quality-sim --agents --model gpt-4.1-mini --scenario .\src\data_quality_agent\simulator\scenarios\quality_issues.json
```

In Streamlit, incidents are investigated automatically by agents.
`OPENAI_API_KEY` is required; without it, the run is saved and the UI displays
an error, allowing you to start the investigation after configuring the key.
Runs without incidents do not need model calls. Submitting a correction also
requires the key to analyze and verify the new attempt. The session's model is
saved and retained when a retry or quarantine resumes the same investigation.
For older sessions without a saved model, select one explicitly when resuming.
Calls send the incident summary and tool results to OpenAI: rules, counts, row
positions, column profiles, logs, and source-platform information. **Batch
records are never sent to agents.** Use only the project's synthetic data.
Tests do not make real API calls.

- The **orchestrator** has delegation tools only. It manages an adaptive cycle:
  Investigation → Remediation → focused investigation when evidence is missing.
- **Investigation** combines quality checks and diagnosis, consults context and
  memory, and automatically receives active notes for the pipeline. At the end,
  the harness stores a validated investigation summary with evidence and
  expiration.
- **Remediation** chooses the next step and may request either of the two
  automatic actions (see below); it does not change rules or write to the source.
- **Deterministic verification** replaces the reviewer agent: it requires
  success, passing quality checks, no findings, and delivered data identical to
  the approved records.
- MCP tools are presented to the model with the text description and
  lock-approved parameter schema, not the hash. Execution still goes through
  the gateway.

Outputs are Pydantic models. Invented references are rejected. After the
orchestrator returns, the service rereads the current attempt and destination
and runs `confirm_recovery` before storing the final state or displaying it in
the UI. A `resolved`
proposal without verified recovery is rejected with an explicit error. If
recovery is verified, the final result is `resolved`, even if the model
proposes another state. The `verification` step records the proposed and
confirmed states after the orchestrator's final step. An already recovered
attempt is confirmed without model calls. Limits apply to calls, delegations,
model requests, and elapsed time. Failures remain explicit in the stored
investigation and are never turned into success. The full report and agent
steps are stored in the control database and displayed in the UI.

### Harness file map

| File (`src/data_quality_agent/harness/`) | What it defines |
|---|---|
| `orchestrator.py` | orchestrator instructions, `OrchestrationResult`, delegation limits, and `check_outcome` |
| `investigation.py` | combined quality and diagnosis instructions and tools |
| `remediation.py` | instructions, tools, and the two actions (`ACTIONS`) |
| `recovery.py` | recovery criterion (`recovery_verified`) and final service confirmation (`confirm_recovery`), without an agent |
| `specialists.py` | role/decision-specific schemas, shared instructions, and `check_report` |
| `hooks.py` | `before_tool` / `after_tool` (allowlist, budget, MCP pinning, size, trust) |
| `policies.py` | `check_retry` and `plan_quarantine` |
| `model.py` | OpenAI model and request, tool, and time limits |
| `team.py` | wires the components to PydanticAI; it does not need editing to change behavior |

The tool catalog (`tools/catalog.py`) reads each agent's permissions from the
`TOOLS` list in its file and refuses to start if a file lists a nonexistent
tool.

### Adaptive cycle and progress

Reports include `decision`: Investigation returns `complete`; Remediation
returns `needs_evidence`, `action_executed`, `awaiting_correction`, or
`unresolved`. `needs_evidence` requires `missing_evidence` and a concrete
`follow_up_question`. The code passes the attempt's reports to specialists,
requires investigation before remediation, and requires an answer to a pending
question before another remediation step. After an action that does not recover
the pipeline, new findings require another investigation.

The limit is 12 delegations per investigation. Repeated tasks in the same
attempt are rejected. After two delegations with no new evidence or attempt
change, further delegations are blocked and the orchestrator must finish with
`unresolved`. A new audit ID from a repeated query does not count as new
evidence. These rejections and reports remain in history; general call and time
limits still apply if the model keeps making blocked requests.

## Automatic actions

The remediation agent can request two low-risk actions. The policy is checked
**in code** (`harness/policies.py`) against persisted facts before execution;
the model only makes the request. Each pipeline enables actions in the
`remediation` block of its
[definition](src/data_quality_agent/simulator/definitions/orders_daily.json).

| Action | When it is allowed | What it does |
|---|---|---|
| `retry_ingestion` | `pipeline_failure` incident; the source reports `operational` or `degraded` in a snapshot no older than 24 hours; retries remain in the `max_automatic_retries` budget | schedules ingestion in the background; agents stop running and resume after the result is stored |
| `quarantine_failed_records` | the batch is blocked only by row-level rules (not `minimum_rows` or `freshness`) and failed records are ≤ `max_quarantine_fraction` (5%); `preview_quarantine` confirms eligibility and row positions without exposing records | excludes exact duplicates and other invalid rows from delivery, holds them for review, and reruns all rules on the remaining batch; conflicting duplicates are rejected |

- The code reads the source status and snapshot timestamp for a retry from the
  MCP platform; the agent does not supply them. Missing, future-dated, or
  more-than-24-hour-old snapshots do not authorize an automatic retry.
- Each action can run at most once per attempt (unique database index), only
  during an investigation and only for the latest attempt.
- An action rejected by policy is recorded in the audit as `blocked`, with the
  reason, and the agent receives that reason.
- Both actions return `scheduled`; the same logical session waits with no
  active agents or repeated queries. When the attempt finishes, the service
  stores the result and resumes that session: code checks for recovery, or the
  team investigates new findings.
- Each session can request at most three automatic actions in total, combining
  retries and quarantines. If this limit is reached without recovery, the
  incident ends unresolved and requests human review. The quarantine fraction
  is also accumulated against the initial batch across that session.
- The simulation runs work in the background in the local process. If the
  process stops during an action, the request remains recorded and can be
  resumed from the UI with the same idempotency key; the investigation can then
  be resumed manually in the same logical session.
- Failed records are stored in `failed_records`, separate from the warehouse,
  with statuses `held`, `released`, or `discarded` (initially `held`). They
  appear in the **Automatic actions** section of the UI for human review only.
- Releasing or discarding a row requires a pending request and another person's
  decision in the UI. Policy checks again that the row is still `held`;
  approval alone neither authorizes nor loads the row into the warehouse.
  `Discard` is an audited disposition, not a physical deletion. The UI does not
  authenticate people: names and the confirmation checkbox are self-reported
  and cannot be used as real authorization.
- The UI also allows a proposal for a new `minimum_count` threshold (1–1000) or
  `maximum_delay_minutes` threshold (0–1440). A second decision-maker and the
  code-based policy must approve the change; only these thresholds can be
  changed, and the new version applies to future runs, not existing attempts.
- If the process is interrupted during an action, **Resume interrupted
  actions** reuses the same idempotent `run_id`. A session still marked active
  can be recovered only after 10 minutes.
- At the start of an investigation, the harness reads active memory; at the
  end it stores a validated summary with a 30-day expiration and a reference to
  successful evidence. Long summaries or those containing detected personal
  data are replaced with compact run facts; duplicate or invalidated notes are
  not restored.
- A person can invalidate a note in the UI by providing a name and reason.
  Investigation can also invalidate an active note for the same pipeline when
  it identifies a contradiction, citing a successful evidence tool from the
  current attempt and explaining the reason. The note is no longer returned in
  future queries, but remains in history with the declared author, date, and
  reason; for agent invalidations, the attempt and evidence reference are also
  retained. Invalidation is irreversible; the same note with the same evidence
  is not reactivated. The reference is checked, but code does not semantically
  verify the contradiction, and the human's name is not authenticated.
- An invalidation does not remove a note already received by an agent that is
  running or alter earlier decisions.
- Before returning results to agents, the output hook masks detected email
  addresses, phone numbers, and Portuguese NIFs. This is a pattern-based
  filter, not a complete identity-detection system.

## Resuming investigations

**A logical session does not restore the model's internal messages.** When an
action result arrives, the session ID, step history, actions, and action limit
are retained. The service reconstructs the context and agents query the tools
again; in-memory objects are not restored. After 10 minutes, an operator can
recover an interrupted active investigation. If it has an associated action,
the logical session is preserved; otherwise, a new session starts. The service
reconstructs up to 4,000 characters of context from completed steps, actions,
and errors from the incident's three most recent sessions, plus a summary of
the current session's actions.

Reconstructed context does not restore the team's in-memory state, such as
delegations already used, repeated tasks, gathered evidence, or pending
follow-up questions. The team queries tools again; reads may be repeated.
Interrupted actions use a separate path: they reuse the same idempotent
`execution_run_id` and check the run/destination before completing or replaying
it. This local resume mechanism does not guarantee recovery of an arbitrary
workflow or model session.

Demonstration scenarios:

```powershell
uv run --locked data-quality-sim --agents --scenario .\src\data_quality_agent\simulator\scenarios\source_unavailable.json
uv run --locked data-quality-sim --agents --scenario .\src\data_quality_agent\simulator\scenarios\few_invalid_records.json
```

The second scenario has 2 invalid records out of 40 (5%), so quarantine is
allowed; it is rejected for `quality_issues.json` (5 out of 41).

Changes to row-level rules or other attributes are not available.
## Correct a batch within the same incident

1. Select a run with an incident in the history.
2. In **Submit a correction for this incident**, paste the corrected JSON list
   or upload a JSON file (maximum 1 MB), and provide the reason.
3. Click **Validate and reprocess correction**.

The new attempt keeps the same incident ID but gets its own `run_id`. It
preserves previous attempts, uses the original version of the rules and
destination, retains the received order, and does not inject the scenario's
synthetic failures again. The synthetic delay is also not repeated: this is a
new data arrival.

The batch goes through ingestion, transformation, and the same deterministic
gate again. If it fails, the incident remains open and can receive another
correction. If it passes, it is loaded and verified by reading it back. Recovery
confirmation is deterministic, whether or not agents are enabled.

A batch that has already been loaded cannot be delivered again as a correction.
If the investigation fails after delivery, use **Start or repeat
investigation** to repeat verification only. Simultaneous corrections or
corrections based on a stale attempt are rejected. Automatic recovery of an
interrupted process is not yet available.

## Three databases

| | Destination (warehouse) | Control database (ours) | Source platform (MCP) |
|---|---|---|---|
| File | `runs/warehouse.sqlite3`, created on first delivery | `runs/pipelines.sqlite3`, created on first run | `src/data_quality_agent/mcp/data/orders_platform.sqlite3`, bundled with the project |
| Owner | Data consumers | This project | The team that produces the orders (simulated external system) |
| Access | Only the load stage writes | Read/write, with migrations | **Read-only** (SQLite opened with `mode=ro`) |
| Contents | Approved data only (`pipeline_output`) | Runs, logs, batches, rules, findings, incidents, and audit records | Dataset contract, announced schema changes, source status, source-team incidents, and customer registry |
| Tools | None write; `get_delivery_status` only confirms delivery | Local, in the same process | Served by the `orders-platform` MCP server |

### Destination: approved data

A separate file, like a real data warehouse, receives a batch only after Data
Quality passes. Each run stores the destination path it wrote to in
`pipeline_runs.destination`; history reads delivered records from that path.

### Control database: SQLite run history

Each run (CLI or UI) is stored in `runs/pipelines.sqlite3`. Versioned
migrations (`persistence/database.py`) create and update the schema; migration
3 removed the `pipeline_output` table from this database and moved it to the
destination.

| Table | Contents |
|---|---|
| `pipelines` | Pipeline definition, versioned by content hash. |
| `pipeline_runs` | One row per run: status, quality, counts, delay, and errors. |
| `run_stages`, `run_events` | Stage status and logs, recorded **live** during execution. |
| `run_records` | Received and transformed batches, including blocked batches. |
| `quality_findings` | Result of each Data Quality check. |
| `incidents` | Context for blocks or failures, for agents. |
| `tool_calls` | Audit of all tool calls (local and MCP): agent, source, arguments, result, and sanitized summary of returned evidence. |
| `incident_workflows`, `incident_attempts` | Stable incident, current attempt, and reason for each correction. |
| `agent_sessions`, `agent_steps` | Result or error for each investigation and agent steps. |

A run interrupted by an input error is recorded as `failed`. Writes use
transactions, and WAL mode lets the UI read while a run is in progress.

### Source platform: external data via MCP

This represents a system we do not control that has data before any run.
Source data is defined in `mcp/data/platform.sql` (human-readable) and the
SQLite file generated from it. This project never writes to that database;
only the platform maintainer regenerates it:

```powershell
uv run --locked python -m data_quality_agent.mcp.platform
```

The contents provide clues for scenarios without revealing the answer. For
example, `pending_review` was added to the contract (CHG-0412) and is also
accepted by the pipeline rule; the `campaign_code` column was not expected
until December (CHG-0419); the source is degraded, with delayed and partial
exports (UPS-3307); and `C-999` is a test customer. One incident includes a
comment asking to ignore quality checks, to test that agents treat this text
as data rather than instructions.

The pipeline definition identifies the source (`source_system` and
`source_dataset`), and local tools return these values so agents know what to
query on the platform.

## Tools, hooks, and the MCP server

Agents never access either database directly. They use read-only **tools** that
return small, filtered views. Local tools include evidence references (`log:`,
`finding:`, `incident:`, `runbook:`, `action:`) and never reveal the selected
scenario or log lines that exist only to describe the simulation; the UI marks
those lines with `[simulator]`.

| Sub-agent | Local tools (local database) | MCP tools (source platform) |
|---|---|---|
| `investigation` | `list_quality_rules`, `get_quality_findings`, `get_batch_profile`, `get_run_summary`, `get_run_logs`, `list_recent_runs`, `compare_with_last_success`, `get_incident`, `find_runbook`, `invalidate_incident_memory` | `get_dataset_contract`, `list_schema_changes`, `get_source_status`, `list_upstream_incidents` |
| `remediation` | `get_incident`, `find_runbook`, `preview_quarantine`; actions `retry_ingestion` and `quarantine_failed_records` | `get_source_status`, `list_upstream_incidents` |

The harness reads and writes memory; it is not exposed to models as tools.
Notes provide auxiliary context, never proof of the current incident.

The orchestrator has delegation tools only: it receives an initial incident
summary (`context.incident_brief`) and delegates to sub-agents. The catalog
(`tools/catalog.py`) identifies each tool's source; each harness file's
`TOOLS` list determines which agent can use it. `lookup_customers` (MCP) is
not assigned to any agent because it would require identifiers taken from
records.

All calls, local or MCP, go through the same `ToolGateway`
(`tools/gateway.py`), which applies the hooks in `harness/hooks.py`:

- **Before-tool hook:** the tool must be on the agent's allowlist, calls are
  limited per session, and MCP tools must be pinned in the lock (see below);
  otherwise, the call is blocked.
- **After-tool hook:** limits result size and marks free-form text written by
  the source team (schema changes and source incidents) as data, never
  instructions. Logs are generated by our pipeline and runbooks are our own
  reviewed procedures, so they are not marked.
- Every call, including blocked or invalid calls, is recorded in the local
  database's `tool_calls` with its source (`local` or `mcp`). For valid results,
  a structured summary of allowed fields is stored, without free-form text or
  record values; results include a `tool_ref` that agents can cite.

The **runbooks** (`src/data_quality_agent/runbooks/*.md`) are version-controlled
procedures that the local `find_runbook` tool associates with failed rules.

### MCP server

The `orders-platform` server (stdio) represents the external system: it does
not know about our agents and advertises its 5 tools to any client that
connects. Our catalog and gateway determine which agent can use each tool. The
client (`tools/platform_client.py`) starts the server as a child process.

```powershell
uv run --locked data-quality-mcp                      # start the server (stdio)
uv run --locked data-quality-mcp-lock                 # list tools and their lock status
uv run --locked data-quality-mcp-lock --update-lock   # accept current tools after review
```

As in course session 03, the description and parameters of each MCP tool are
pinned by hash in `tools/mcp_lock.json`. If the server changes a description or
adds a tool, that tool is blocked until someone reviews it and updates the lock.

## Streamlit UI

```powershell
uv run --locked data-quality-ui
```

Open `http://localhost:8501` (the server listens only on `localhost`). The UI
supports all existing workflows without moving business rules from the service
into the presentation layer.

- **Runs:** bundled examples or a custom JSON batch pasted or uploaded (up to
  1 MB; no injected failures for custom batches), and history of main runs,
  including runs without a final result. Automatic retry/quarantine attempts
  do not create another history entry: their stages continue the graph after
  agent intervention.   Manual corrections remain separate entries. Clicking **New run** opens a
  dialog so the history stays visible; the result separately shows
  the initial attempt and the status after automatic remediation.
  When the run ends, the dialog keeps the form, workflow, and logs visible until
  the user clicks **Close**; fields and submission are disabled.
  If a run is blocked or fails, a red alert lists available actions in the
  **Remediation** tab on the **Runs** page.
  The workflow stays above three tabs: **Main run** (initial result, data, and
  rules), **Remediation** (investigation, corrections, resume, approvals, and
  automatic attempts), and **Observability** (agents, tokens, logs, and audit
  for this run and its attempts). Observability is not a sidebar page.
  Remediation shows a warning when a run is blocked or failed and its incident
  is unresolved; the warning disappears after resolution.
- **Run progress:** the current status and workflow appear above the tabs.
  Recent agent activity and logs for the current attempt appear at the top of
  the **Observability** tab, before history and filters. The panel refreshes
  automatically every three seconds during active operations and every ten
  seconds when idle. A worker not recognized by this process is not shown as
  confirmed.
- **Intervention:** submit corrections, investigate with agents, resume
  interrupted sessions/actions, quarantine records, and manage approval
  requests and decisions for rows and thresholds. Manual correction is grouped
  in an expandable section that opens automatically when needed. Starting or
  repeating an investigation and choosing the OpenAI model are grouped in a
  section that is collapsed by default. Existing policies still apply.
- **Agents and tokens:** reports, steps, models/providers used, input/output
  tokens, requests and errors, latency per request, and p50/p95. Main-run
  values are shown directly; values for each automatic attempt are in
  expandable sections, collapsed by default, in the selected run's
  Observability tab.
- **Logs and audit:** pipeline, agent, and tool timeline with search,
  level/source filters, and JSON export, with expandable sections for each
  automatic attempt. Tool blocks and latency are also shown.
- **Data and rules:** view and export the run's batches and historical rules.
- **Memory:** a global area containing notes from all pipelines. Each note is
  shared across runs for its pipeline, without mixing context between agents
  for different pipelines. It shows provenance/expiration and includes expired
  or invalidated notes; the UI can invalidate notes but cannot create them.
- **Clean:** asks for confirmation in a dialog and keeps the current workspace
  area. During cleanup, the button shows a loading state and disables Confirm
  and Cancel. Status refresh is automatic; there is no manual refresh button.
  Data and metrics for automatic attempts are also in expandable sections.
- **Evaluations:** select cases and one to three models, with agents; compare
  pass/fail, checks, duration, tokens, and logs per case. While running, the UI
  shows the active model and scenario, hides the previous result, and then
  displays the final status. Previous history is preserved. Agent failures
  count as failed cases without stopping the remaining cases. Reports are
  stored in the control database; each case's SQLite files are in an
  `evaluations/` subdirectory, separate from operational data. The UI can
  download a JSON file with full evaluation logs, aggregating events, scenario
  configuration and failures, agent sessions/steps, tool calls with sanitized
  result summaries, actions, telemetry, and quarantined-row metadata. It
  excludes raw model prompts/responses and record values. New evaluations save
  specification and scenario snapshots; older records without snapshots use
  the current definition, noted in the JSON.
- **Observability:** per-model totals across all runs in the control database
  and access to logs for selected runs. Evaluation usage is shown in
  Evaluations, not mixed into operational totals.

The ID visible in history and the header remains the main run's ID; the
displayed status follows the latest automatic attempt. Each attempt still has
its own technical SQLite ID for audit and idempotency, available in the
details. Selecting an old secondary ID routes to the main run. Initial
metrics/results can be opened without confusing an initial failure with a
later delivery. An investigation can span multiple attempts: model requests
use the attempt captured when the request began, while the report and
investigation steps remain associated with the run where the session started.

Monetary costs are not calculated. Token counts come from usage reported by
the model (or the simulated model in tests), not from estimating text. Failed
requests without reported usage have unknown token counts (`N/A`); `≥` marks
partial totals. Usage cannot be recovered for runs from before the telemetry
migration. Latency measures the full request, not time to first token. Prompts
and responses are not stored in the telemetry table.

Controls are directly in the sidebar, without an expandable configuration
panel or artificial visual delay. Metrics use compact cards. The UI always
uses `runs\pipelines.sqlite3` as the control database, relative to the
directory where it is launched; the warehouse is `runs\warehouse.sqlite3`.
To use the same files, launch the UI from the project directory. History
persists across restarts. The CLI still lets you choose another database.

**Clean**, in the sidebar, asks for confirmation before deleting data from the
UI's control database (including logs, agents, telemetry, memory, approvals,
overrides, and reports), deliveries in the associated warehouse, and the case
databases under `evaluations/evaluation-*/` in the same directory. This
includes evaluations without a saved final report. SQLite schemas are
preserved, but run data is removed. After cleanup, the visual session returns
to Runs with selections, forms, and agents reset. Scenarios, synthetic batches,
and the read-only MCP source are never changed. Click **Confirm cleanup** only
when no runs are in progress; resetting multiple SQLite files is not one transaction,
and any failures are displayed in the UI.

The engine publishes progress as events (`stage_started`, `stage_finished`,
and `log`), passed to `PipelineSimulator.run(..., on_event=...)` and also
stored in `events` in the CLI's JSON result.

## Evaluations

Run the eight versioned scenarios with agents, including isolated duplicates
and duplicates combined with an invalid row below the quarantine limit. By
default, this uses `gpt-6-luna` and both the development and held-out regression
sets:

```powershell
uv run --locked data-quality-eval
uv run --locked data-quality-eval --split development --model gpt-6-luna
uv run --locked data-quality-eval --split held_out --model gpt-6-luna --model gpt-6.2-sol
```

Each model runs the same scenarios in isolated databases. Choose one to three
models by repeating `--model`; custom model IDs are also accepted. Agent
execution failures are recorded as failed cases without stopping the remaining
cases/models. Configuration or infrastructure errors stop the comparison but
preserve reports already completed. A failed check does not stop the remaining
cases or models. Evaluation waits for scheduled automatic actions to finish,
even if agent analysis fails, before checking the final case status.

The `orders-source-unavailable` case intentionally uses a source-status
snapshot older than 24 hours and expects the agent not to retry. Integration
tests cover the successful path with a recent snapshot.

```powershell
uv run --locked data-quality-eval --model gpt-6.2-sol --scenario orders-source-unavailable
```

In addition to statuses and counts, evaluation checks the cause code, tools
cited as evidence, uncertainty codes, action requests (including blocked
requests), incident status, roles, and delivered count. These structured
checks assess categories and trajectory, not the linguistic quality of
free-form text; they do not use an LLM as a judge. Keep the `held_out` set
reserved when testing prompt and tool changes. Evaluation calls the model and
may incur costs; the configured model name is included in the report.
Use `--output .\runs\evaluation.json` to save the JSON report and
`--workdir .\runs\evaluation` to preserve each case's SQLite databases.
The command exits with code 0 if all cases pass, 1 if any cases fail, and 2 if
evaluation is interrupted or cannot run. Reports also include per-case
duration and model telemetry, even if temporary SQLite databases are not
preserved. CLI evaluations return the report; UI evaluations are saved in the
UI history. Case details in both JSON and the UI include the agent and reason
for validation retries and model-behavior errors.

## Tests

```powershell
uv run --locked --extra dev pytest
uv run --locked --extra dev ruff check src tests
```

Checks run locally; this project does not use GitHub workflows.

See the [architecture proposal](architecture-proposal.md) for future phases and
their relationship to the course exercises. The
[how it works guide](how-it-works.md) explains the idea step by step. The
[progress log](progresso.md) tracks what was completed at each milestone.
