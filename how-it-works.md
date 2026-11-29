# How the project works

This guide describes the **implemented application**, not a future design.
It is a local academic simulator using synthetic order data. It runs real
quality checks, stores results in SQLite, and can use OpenAI agents to
investigate incidents and request tightly controlled simulated actions.

The important distinction is: **agents interpret evidence; code decides what
is allowed and verifies whether recovery actually happened.**

## 1. Start the application

With Python 3.10 or later and `uv` installed, run these commands from the
repository directory:

```powershell
uv sync --locked --extra dev
Copy-Item .env_example .env
```

Set `OPENAI_API_KEY` in your local `.env` to use agent investigations and
model evaluations. Never commit the key. Choose an OpenAI model you can access
in the interface or CLI; the key alone does not guarantee model access,
connectivity, or a successful response.

Start the interface:

```powershell
uv run --locked data-quality-ui
```

Alternatively, run a deterministic simulation without calling a model:

```powershell
uv run --locked data-quality-sim
```

These are alternatives: the simulator CLI does not need to run alongside the
UI. See the [README](README.md) for additional commands and configuration.

You do not need to create or populate the runtime databases manually.
The control database is created and migrated automatically; the warehouse is
created on the first approved load. History and memory initially contain no
entries. The synthetic source-platform database ships with the project.

## 2. Submit and validate a batch

In **Runs**, open **New run**, choose the model, and select either:

- **Sample scenario:** bundled synthetic orders with a reproducible scenario,
  such as healthy data, duplicates, invalid values, schema drift, delayed data,
  low volume, or source unavailability.
- **Custom batch:** upload or paste a JSON list of objects, up to 1 MB. The
  uploaded file takes priority. This uses `orders_daily` without injecting
  sample-scenario faults.

The order columns are `order_id`, `customer_id`, `amount`, and `status`.
The simulator normalizes the `status` text, then applies deterministic
rules. These checks do not use a language model.

The bundled [pipeline definition](src/data_quality_agent/simulator/definitions/orders_daily.json)
combines pipeline-specific rules with the
[general rule library](src/data_quality_agent/simulator/rules/general.json):

| Check | What it verifies |
|---|---|
| Schema | Columns match the expected structure. |
| Required values | The customer identifier is present. |
| Uniqueness | Order identifiers are not repeated. |
| Numeric range | Amounts are within the configured bounds. |
| Allowed values | Order status belongs to the configured list. |
| Referential integrity | Customer identifiers belong to the configured reference values. |
| Volume | The batch contains at least 30 records by default. |
| Freshness | The simulated source delay is no more than 60 minutes by default. |

The reference-value check is deterministic; it is not a live query to a
production customer system. Freshness also uses the simulator's recorded
delay, not a real external ingestion monitor.

### What the result means

- **Succeeded / quality pass:** the approved batch was loaded into the
  warehouse and read back successfully.
- **Blocked / quality fail:** findings prevent loading. The run and incident
  are retained for investigation or correction.
- **Failed:** an operational problem, such as an unavailable source or
  delivery failure, prevented completion. If ingestion never reached quality
  checks, quality is `not_run`, not a fabricated pass.

Blocked or failed attempts do not replace previously approved deliveries.
An incident remaining open can be the correct result: the application does
not invent data or weaken rules just to finish successfully.

## 3. Keep data, history, and source evidence separate

There are three SQLite databases with different responsibilities:

| Database | Default location | Contents and access |
|---|---|---|
| Control | `runs/pipelines.sqlite3` | Runs, definition versions, events, batches, findings, incidents, actions, approvals, memory, evaluation reports, and telemetry. |
| Warehouse | `runs/warehouse.sqlite3` | Approved deliveries, separate from the control database. |
| Source platform | `src/data_quality_agent/mcp/data/orders_platform.sqlite3` | Bundled synthetic dataset contracts, schema changes, source-status snapshots, upstream incidents, and customer registry; opened read-only by MCP. |

The UI uses the default control path relative to its working directory.
The simulator CLI can select other control and warehouse paths.
Evaluations use isolated per-case databases rather than the normal run history.

Events are persisted while a run progresses, not only at completion.
History can therefore show an active or interrupted attempt, and a new UI
session can reconstruct results from the database.

## 4. Investigate an incident with agents

The UI automatically attempts an agent investigation when a newly submitted
run produces an incident. A healthy run does not require a model call.
Missing credentials or a failed model request produce an explicit error;
they do not turn a blocked batch into an approved one.

In the simulator CLI, agents are opt-in through `--agents`:

```powershell
uv run --locked data-quality-sim --agents --scenario .\src\data_quality_agent\simulator\scenarios\few_invalid_records.json
```

The implemented team has **one orchestrator and two specialists**:

| Component | Responsibility |
|---|---|
| Orchestrator | Delegates tasks, passes reports between specialists, and chooses the next investigation step. It has no direct data or action tools. |
| Investigation | Reads relevant findings, rules, logs, summaries, history, runbooks, memory, and permitted source-platform evidence. Reports the observed failure category, citations, and uncertainty. |
| Remediation | Uses the investigation evidence to request an allowed automatic action, ask a focused evidence question, or recommend human intervention. |

Delegations are sequential. Specialists communicate through the orchestrator,
not directly with one another. There is no separate reviewer agent:
recovery verification is deterministic code.

The orchestrator starts with Investigation, then consults Remediation.
If a focused question can be answered with available evidence, it routes the
question back to Investigation. After an action creates new findings,
the new attempt must be investigated before another remediation decision.
Budgets, repeated-task checks, and no-progress limits prevent unlimited loops.

### What agents can see and do

Agents do not receive batch records. Their tools return bounded views such as
rules, counts, row positions, profiles, logs, and evidence references.
People can inspect the synthetic records in the UI.

All tool calls pass through the shared gateway:

1. Before-tool checks enforce the agent allowlist, current-run scope, call
   budget, action availability, and approved MCP tool definitions.
2. Local tools query persisted context; MCP tools query the synthetic source
   platform. Investigation receives only the MCP tools relevant to the
   observed failure. Remediation receives validated source evidence through
   the handoff, not its own source-platform tool access.
3. After-tool checks limit result size, redact recognized personal-data
   patterns, and mark applicable source text as untrusted.
4. Calls, rejections, errors, and evidence references are audited.
   Structured agent reports must cite references actually observed.

MCP tool names, descriptions, and parameter schemas are pinned by hash.
Changed or unreviewed definitions are blocked. These controls do not provide
real user authentication or guarantee that every kind of sensitive text will
be recognized.

## 5. Perform only permitted automatic actions

The Remediation agent has two automatic actions. A request is not permission:
the action policy independently checks the persisted facts.

| Action | Conditions and effect |
|---|---|
| `retry_ingestion` | Applies to a failed pipeline incident, within the pipeline's retry budget. Source evidence must report `operational` or `degraded`, with a valid snapshot no more than 24 hours old. It creates a new simulated ingestion attempt. |
| `quarantine_failed_records` | Applies to an eligible quality-blocked batch with identifiable failed row positions. It holds those rows in the control database and runs the remaining batch through all quality checks again. |

The example pipeline allows at most **two automatic retries per incident**
and a **5% quarantine fraction**. A logical investigation session allows at
most **three automatic actions**; accumulated quarantine is also bounded
against its initial batch.

Quarantine cannot solve batch-level freshness or minimum-volume failures.
Conflicting records with the same unique key require source-owner review;
the system does not arbitrarily choose which version is correct.
A stale or unavailable source snapshot prevents retry, even if retry would
otherwise be useful. The bundled source data are snapshots, not a live
availability service.

Automatic actions run in a background worker. The investigation records
`waiting_for_action` and yields while the new attempt runs. The result then
resumes the same logical session with persisted context.

```mermaid
flowchart TD
    A[Submit a sample scenario or custom batch] --> B[Run deterministic pipeline and persist events]
    B --> C{Run result}
    C -- Succeeded --> D[Approved delivery verified in warehouse]
    C -- Blocked or failed --> E[Persist incident and findings]
    E --> F[Agent investigation if requested and available]
    F --> G[Orchestrator consults Investigation and Remediation]
    G -- Focused evidence gap --> F
    G -- Automatic action request --> H{Code policy permits it?}
    H -- Yes --> I[Schedule a new attempt for the same incident]
    I --> B
    H -- No --> J[Explain the rejection and retain the incident]
    G -- Human intervention needed --> J
    D --> K[Code confirms recovery when closing an investigated incident]
```

The loop is bounded; it is not a promise that every incident will recover
automatically.

### Example: two invalid orders

The bundled `orders-few-invalid` scenario contains 40 orders, with two isolated
invalid rows. The initial attempt is blocked. If Remediation requests
quarantine, the policy permits holding 2/40 rows, the remaining 38 orders are
revalidated, and only an approved delivery reaches the warehouse.
The held rows remain available for human review.

This recovery path is implemented and covered by scripted-model tests.
A particular real model may fail to choose or complete it; the guide does not
guarantee a model response.

## 6. Verify recovery and handle manual decisions

Before accepting an investigated incident as `resolved`, the service checks
the latest attempt:

- pipeline status is `succeeded`;
- quality status is `pass`;
- there are no findings;
- delivered records read from the warehouse match the approved records.

The final verification runs after the orchestrator returns, before saving the
final incident outcome. Its recorded step distinguishes the proposed status
from the confirmed status. A model claiming recovery without that evidence
causes an explicit verification error, not a false resolution.

When intervention is needed, open the run's **Remediation** tab:

- **Start or repeat investigation:** analyze the latest saved attempt using
  the selected model. This does not reprocess its data or apply new thresholds.
- **Submit a manual correction:** supply corrected JSON and a reason.
  A new attempt stays linked to the incident and uses its original rules and
  destination, without reinjecting sample-scenario faults.
- **Record disposition approvals:** one requester proposes releasing or
  discarding a held row; a different decision-maker approves or rejects it.
  Approval changes the row's disposition only. **Released rows are not
  automatically delivered to the warehouse.**
- **Rule-change approvals:** propose a bounded minimum-volume threshold
  (1-1000) or freshness threshold (0-1440 minutes). Approval affects future
  new runs, not saved attempts or corrections using the original definition.
  This interface cannot change arbitrary row rules or disable quality checks.

Requester and decision-maker names, including the confirmation checkbox,
are self-reported. They do not authenticate people or provide production
access control.

## 7. Use the workspace and retain history

The sidebar contains **Runs**, **Evaluations**, and **Memory**.
Each selected run has three tabs:

| Tab | Contents |
|---|---|
| Main run | Initial attempt's result, data, metrics, and historical rules. |
| Remediation | Investigation, manual corrections, actions, quarantine, approvals, and automatic-attempt data. |
| Observability | Agent activity, recent logs, investigation history, tokens, latency, and audited tool calls for that run and its automatic attempts. |

Blocked or failed runs needing attention mark the Remediation tab with a
warning. Automatic retry/quarantine attempts continue the same visual
workflow; their technical IDs are retained. Manual corrections remain
separate history entries linked to the same incident.

The New run dialog stays open after completion until the user selects
**Close**. Its submitted controls are disabled, and blocked/failed results
show a prominent message directing the user to Remediation.

Active monitoring refreshes every 3 seconds; idle monitoring uses 10 seconds.
Recent agent activity and logs are inside Observability rather than above
the tabs. Token measurements and latency come from stored model-request
telemetry; unknown usage is not replaced with zero. Monetary costs are not
calculated.

**Clean up** asks for confirmation and clears workspace control data,
warehouse deliveries, and retained evaluation-case data in the same folder.
It also removes memory, approvals, overrides, reports, and telemetry.
Schemas, scenarios, sample data, and the bundled MCP source are preserved.
Use cleanup only when no runs are in progress.

## 8. Reuse memory and resume interruptions

### Memory

The Memory page lists notes across pipelines, but agents use notes only for
their own pipeline. Active memory is loaded automatically as supporting
context, **never as proof of the current incident**.

Validated investigation reports can produce concise notes with successful
tool provenance. Automatic notes use a 30-day lifetime and a 500-character
content limit; an unsafe or oversized report can be reduced to compact
evidence-backed facts rather than copied wholesale.

A person can invalidate a note with a name and reason. Investigation can
invalidate an active note using a successful evidence reference from the
current attempt. Expired and invalidated notes are excluded from active
context; their provenance and invalidation history remain recorded.
Code checks the reference and policy, not the semantic truth of the claimed
contradiction.

### Resume

Actions persist an execution key. Controlled recovery reuses it, checks for
an already persisted outcome, and handles partial delivery before replay.
It does not simply create another unrelated delivery.

The worker queue is local to the process. After a restart, recovery may need
manual intervention through Remediation. Active work cannot be recovered
while still running; abandoned investigations are subject to a 10-minute
stale-session threshold.

Resumed investigations reconstruct bounded context from stored steps and
actions, using the retained model where required. An interrupted investigation
without an associated action starts a new session. The system does **not**
restore the complete previous conversation or volatile team state.

## 9. Evaluate outcomes without confusing them with model guarantees

Eight version-controlled acceptance cases are split into `development` and
`held_out`. Checks cover pipeline/quality status, findings, delivery counts,
and, for agent evaluations, cause categories, audited citations, uncertainty,
requested/executed actions, and participating roles.

- The **Evaluations UI and `data-quality-eval` CLI use configured OpenAI
  models**, comparing one to three selected models. They need credentials
  and connectivity.
- The backend `evaluate_cases()` function defaults to deterministic evaluation
  without agents. The test suite also uses local scripted models to exercise
  agent behavior without external API calls.

For example, run the offline regression suite:

```powershell
uv run --locked python -m pytest
```

Or run a real model evaluation:

```powershell
uv run --locked data-quality-eval --split held_out
```

Per-case databases are isolated. The UI retains evaluation history, reports,
usage, diagnostics, and case logs; the CLI can retain databases with
`--workdir` and export JSON with `--output`.

Evaluation does not assign a complete semantic-quality score to free-form
diagnosis text. Passing tests or a small acceptance set does not establish
the general reliability of every real model.

## 10. Understand the code boundaries and limits

The backend is a **service architecture implemented with classes**:

- [PipelineService](src/data_quality_agent/service.py) is the facade used by
  the CLI, UI, and evaluator. It owns execution, corrections, cleanup, and
  repositories.
- [ActionService](src/data_quality_agent/services/actions.py) owns automatic
  actions, background execution, and action recovery.
- [InvestigationService](src/data_quality_agent/services/investigation.py)
  owns investigation sessions and checkpoint reconstruction.
- The simulator performs deterministic processing; persistence repositories
  store facts; the harness coordinates agents and enforces output contracts;
  the tool gateway mediates evidence and actions.
- Streamlit modules collect input and display service results. Internal
  views live in `ui/screens/`, avoiding Streamlit's reserved `pages/`
  auto-navigation directory.

The application is not a production ingestion platform or a fully autonomous
repair system. It does not connect to real pipelines, authenticate users,
perform arbitrary corrections, restore full agent state after a restart,
calculate monetary model costs, or completely evaluate free-form diagnosis
quality.

For the broader target design and future scope, read the
[architecture proposal](architecture-proposal.md). Those aspirations are
separate from the implemented workflow described here.
