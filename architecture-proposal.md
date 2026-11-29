# Project and architecture proposal

## Local Agent-Based Data Quality System

**Status:** target architecture; current implementation is summarized separately below
**Context:** academic project for `course-02-agentic-ai`
**Intended deployment:** local, with synthetic data and simulated services

This document describes the intended design; it should not be read as a
statement that every criterion has already been implemented. For current usage,
see the [README](README.md) and [progress log](progresso.md). Sections marked
as targets are aspirations; existing limitations are described in the status
table and implementation notes.

## 1. Summary

This proposal describes a local system that detects and investigates data
quality problems in simulated pipelines. A persistent workflow coordinates
specialist agents, queries tools and runbooks, requests approval for sensitive
actions, and verifies effects before closing an incident.

The model is not authoritative for permissions or system state: deterministic
services enforce those decisions. Agents interpret evidence and recommend or
request actions; controlled tools read the simulator's actual state and
perform permitted operations.

The project will initially reside in `projects/agentic-data-quality/`, but
will have its own configuration, code, tests, and documentation. It should not
depend on this repository's main package, so it can later be moved to an
independent repository.

## 2. Problem and opportunity

Data quality problems—such as nulls, duplicates, rule violations, schema
changes, delays, and volume anomalies—are often detected after affecting
reports or downstream processes. Investigation may require correlating
metrics, validation results, logs, recent changes, and operational procedures.

Rule-only approaches detect known conditions, but do not by themselves
coordinate investigation of ambiguous causes, evidence selection, or
communication between teams. An agent can help summarize and relate evidence
and choose the next step. However, an agent conversation is not sufficient:
actions and conclusions must be constrained by contracts, permissions,
persistence, and code-based checks.

The project demonstrates this combination in a reproducible environment
without access to production data or infrastructure.

## 3. Users and needs

| User | Key needs |
|---|---|
| Data Engineer | Identify affected pipelines, likely causes, and dependencies; safely recover the run. |
| Data Quality Engineer | Review rules, samples, and metrics; distinguish real failures from false positives; track trends. |
| Data operations / on-call | Prioritize incidents, consult runbooks, approve actions, and confirm recovery. |
| Instructor or evaluator | Reproduce scenarios, inspect decisions and tools used, and compare results against explicit criteria. |

## 4. Goals and boundaries

### First-version goals

- Create and run simulated pipelines with synthetic data and deterministic
  scenarios.
- Detect nulls, duplicates, rule violations, out-of-range values,
  referential-integrity problems, schema changes, failures, delays, and volume
  anomalies.
- Persist pipelines, runs, incidents, evidence, actions, approvals, audit
  events, and local memory in SQLite.
- Coordinate an orchestrator and specialist agents with distinct
  responsibilities and Pydantic contracts.
- Expose selected local tools, including through MCP, without giving agents
  arbitrary access to the database or operating system.
- Request approval for actions configured as sensitive and confirm the
  observed effect before declaring an incident resolved.
- Resume interrupted workflows without repeating actions that have already
  completed.
- Provide a Streamlit observability UI with no business logic in the
  presentation layer.
- Run tests and evaluations without requiring model calls.

### First-version boundaries

- Does not connect to real pipelines, clouds, databases, or ticketing systems.
- Does not change real business data or execute arbitrary commands.
- Is not a multi-user or remote service; the UI, SQLite, and MCP servers are
  local.
- Does not include machine learning for advanced statistical detection; it
  starts with rules and evaluable synthetic metrics.
- Does not include vector memory; initial memory is structured and filtered
  in SQLite.
- A model provider can be configured for agent runs. If a remote service is
  used, that request may leave the machine; keys belong in `.env`, and
  evaluation mode should support local fake models. A fully offline mode may be
  added if it becomes a requirement.

## 5. Role of Meridian

The existing Meridian is a simulator for a fictional exchange: it models
components, incidents, metrics, logs, tools, actions, approvals, and
evaluation. It is not, by itself, a data pipeline or Data Quality rules
simulator.

This proposal therefore uses Meridian as a **practical and educational
reference** for:

- seeded scenarios, reproducible failures, and observable evidence;
- traceable tools and idempotent actions;
- execution and validation against explicit criteria;
- MCP integration with a catalog and permission controls;
- memory with provenance, expiration, corrections, and isolation;
- evaluation of outcomes and agent trajectories.

The project will implement its own pipeline simulator and synthetic datasets,
with abstractions inspired by these patterns. The core domain will not import
`meridian` or depend on its exchange models. A simulator interface will allow
the local implementation to be replaced later without changing agents or
workflow services.

### Ingestion and intervention flow

The simulator should represent a pipeline, not merely produce metrics:
**JSON input → transformation → deterministic Data Quality checks →
SQLite load**. In the initial example, the transformation normalizes the
`status` text and the load is confirmed by reading from the destination.

If quality checks fail, loading is blocked and the agent intervention point
remains pending. In a future integration, agents may investigate the incident
and request permitted ingestion recovery or reprocessing actions. After an
action, affected stages and the same deterministic checks must run again
before loading the data. A model's opinion does not replace this control.

Ingestion, transformation, the gate, destination, persistence, local tools,
MCP, PydanticAI orchestration, bounded actions, local approvals, memory, UI,
and structured agent evaluation are implemented. Resolution remains
conditional on code-based verification. Approval identities are not
authenticated; semantic evaluation checks structured categories, not the
quality of free-form text; and resume uses reconstructed context rather than
restoring previous volatile state. The logical session is preserved while
waiting for an action.

## 6. Target architecture

```mermaid
flowchart TB
    U[Local user] --> UI[Streamlit: presentation and observability]
    UI --> APP[Application Services]
    APP --> WF[Workflow Executor and recovery]
    APP --> SIM[Pipeline simulator]
    WF --> ORQ[Orchestrator agent]
    ORQ --> QI[Investigation: quality, causes, and memory]
    ORQ --> REM[Remediation sub-agent: bounded action]
    WF --> VER[Deterministic recovery verification]
    QI --> G[Before/after-tool hooks and Tool Gateway]
    REM --> G
    G --> TOOLS[Local pipeline, quality, runbook, incident, and action tools]
    G --> MCP[MCP: source platform, tools pinned by hash]
    MCP --> EXT[(Platform SQLite, read-only)]
    TOOLS --> SIM
    TOOLS --> DB[(SQLite and repositories)]
    WF --> DB
    APP --> DB
    RUN[Evaluation harness] --> WF
    RUN --> DB
```

### Layers and responsibilities

| Layer | Responsibility |
|---|---|
| Presentation | Streamlit starts runs, selects scenarios, and displays logs and metrics. It contains no business rules. |
| Application Services | Use cases for running pipelines, opening/investigating incidents, approving actions, and resuming workflows. |
| Workflow Executor | Stores checkpoints, transitions, attempts, and events; validates agent inputs and outputs; implements recovery. |
| Agents | Interpret requests and evidence and return structured contracts. They do not access SQLite, files, or the simulator directly. |
| Tool Gateway and hooks | Hooks before each tool (allowlist catalog, identity, scopes, authorization, and approval), after each tool (audit and guardrails), and at the end of a run (evidence requirement). They apply equally to Python and MCP tools. |
| Tools and domain services | Implement queries, Data Quality rules, runbooks, and actions; return typed, traceable results. |
| Simulator | Produces synthetic data, runs, failures, metrics, and observable action effects. |
| Persistence | SQLite accessed through repositories; transactions for workflow state, audit, approvals, and actions. |
| MCP | Source-platform server: read-only external system with its own database. MCP tools are pinned by hash and pass through the same gateway and policies as local tools. |
| Evaluation harness | Runs deterministic cases, collects trajectories, and compares effects and results with expectations. |

### Implementation status as of 2026-11-28

| Area | Current status and known limitation |
|---|---|
| Pipeline and persistence | Deterministic simulator, runs/incidents in SQLite, and a separate destination; corrections retain the original rules. |
| Agents and tools | Orchestrator and Investigation/Remediation with Pydantic contracts, shared gateway, allowlist catalog, MCP pinning, and audit. |
| Actions and approvals | Retry and quarantine run in the background; the same logical session waits and resumes with the result. The limit is three actions per session, and accumulated quarantine stays within the initial batch fraction. The queue is local to the process; if it stops, resume is manual. Requester/decision-maker names are not authenticated. |
| Resume | Interrupted actions reuse the execution key; older investigations are closed and restarted with up to 4,000 characters of reconstructed context, not the team's full state. |
| Evaluation | Cases with typed checks for cause/evidence/uncertainty and trajectory, split into `development` and `held_out`, with up to three models compared; free-form text quality and broader comparison remain pending. |
| UI and observability | Streamlit, persisted events/logs, history, telemetry, and local approval interface. |

### Current service and frontend organization

The application uses class-based services independently of Streamlit.
`PipelineService` remains the public facade in `service.py`, composing
`ActionService` and `InvestigationService`. Repository initialization, pipeline
execution, manual corrections, and cleanup remain in the facade; the composed
services own automatic actions/recovery and investigation/checkpoints.

The frontend is organized by presentation responsibility:

```text
src/data_quality_agent/
  constants.py
  service.py
  services/
    actions.py
    investigation.py
  harness/
    team.py
    evidence.py
    memory.py
  evaluation/
    runner.py
    checks.py
  ui/
    app.py
    constants.py
    forms.py
    components.py
    screens/
      workspace.py
      runs.py
      memory.py
    dialogs/
      new_run.py
      cleanup.py
    presentation/
      styles.py
      graph.py
      activity.py
      runs.py
```

The remaining simulator, persistence, tools, and MCP modules retain their
responsibilities. Shared constants replace duplicated paths and limits without
making them configurable. The existing service import and component exports
remain supported. Internal helper imports and test monkeypatches follow their
new owning modules.

Internal screens use `screens/`, not Streamlit's reserved `pages/` directory,
so module filenames do not appear as extra navigation entries.

### Intended code organization

This is the target structure. `simulator/`, `persistence/`, `tools/`, `mcp/`,
`runbooks/` (inside the package so it ships with it), `ui/`, `services/`,
`service.py`, and `context.py` already exist. The broader structure below is
still a target, not a requirement to create empty folders:

```text
agentic-data-quality/
├── README.md
├── architecture-proposal.md
├── pyproject.toml
├── uv.lock
├── .env_example
├── src/data_quality_agent/
│   ├── domain/             # entities, contracts, and policies
│   ├── services/           # use cases and business rules
│   ├── harness/            # agent harness: one file per agent, hooks, policies, and PydanticAI team
│   ├── evaluation/         # versioned cases and results/trajectory evaluator
│   ├── tools/              # interfaces and permitted tools
│   ├── mcp/                # MCP server and source-platform data (read-only)
│   ├── simulator/          # pipelines, synthetic data, and scenarios
│   ├── persistence/        # SQLite, repositories, and migrations
│   ├── workflows/          # executor, states, and recovery
│   └── ui/                 # Streamlit pages and components
├── runbooks/
├── scenarios/
├── evaluations/
└── tests/
    ├── unit/
    ├── integration/
    └── e2e/
```

The installable package is independent of `gen-ai-course`; the project
directory can become the root of the new repository.

## 7. Agents, contracts, and boundaries

All results used by another component are validated by Pydantic models.
Contracts should include run/incident identifiers, explicit status, evidence
with provenance, uncertainty, recommendations, and references to tools used.
Free-form text does not authorize an action.

| Agent | Responsibility and boundary |
|---|---|
| Orchestrator | Interprets the request, identifies the pipeline and incident, delegates work, integrates responses, and controls progress. It does not execute SQL or actions directly. |
| Investigation | Combines quality and diagnosis: rules, findings, profile, logs, history, source, and memory. Returns evidence, causes, and uncertainty; does not change data or rules. |
| Remediation | Turns an authorized task into a permitted action. It does not define permissions, approve its own action, or declare success based on its response. |
| Code-based verification (not an agent) | Requires the pipeline to complete, quality to pass, no findings, and the delivered data read back to match the approved batch. Determines `resolved`. |

The orchestrator starts with Investigation and passes conclusions and
constraints to Remediation. Remediation may return `needs_evidence`, with gaps
and a focused question. Code requires follow-up before further remediation.
Repeated tasks are rejected, as are further delegations after two without
progress; the maximum is 12.

## 8. Main workflow

```mermaid
sequenceDiagram
    actor User as User / simulator
    participant App as Application Service
    participant WF as Workflow Executor
    participant O as Orchestrator
    participant Q as Investigation
    participant RM as Remediation sub-agent
    participant H as Hooks and Tool Gateway
    participant T as Local tools / source MCP
    participant A as Authorization / approval service
    participant V as Deterministic verification
    participant DB as SQLite

    User->>App: Run pipeline or investigate incident
    App->>WF: Create workflow with selected context
    WF->>DB: Persist run and initial state
    WF->>O: Provide blocked incident
    O->>Q: Task: analyze quality and causes
    Q->>H: Chamada de tool
    H->>T: Before-tool hook: allowed
    T-->>H: Result (after-tool hook: audit and guardrails)
    H-->>Q: Verified result
    Q-->>O: Structured findings and evidence
    O->>RM: Choose next step
    opt Evidence is missing
        RM-->>O: needs_evidence e pergunta focada
        O->>Q: Investigate only the gap
        Q-->>O: Additional evidence or explicit uncertainty
        O->>RM: Reassess using the attempt reports
    end
    O->>WF: Checkpoint with integrated results
    WF->>DB: Save checkpoint
    opt An action is possible
        O->>RM: Task: prepare action with evidence and constraints
        RM->>H: Request local action tool
        H->>A: Before-tool hook: identity, permission, and policy
        alt Approval required
            A-->>User: Create pending approval request
            User->>A: Approve or reject
            A->>DB: Record decision, author, and scope
        else Action not allowed
            A-->>H: Reject with auditable reason
            H-->>RM: Rejection
        end
        H->>T: Execute permitted action with idempotency key
        T->>DB: Store intent, result, and audit
        T-->>H: Result (may be unknown)
        H-->>RM: Verified result
        RM-->>O: Action result
        Note over T,WF: The tool has already run the new attempt and gate before returning
    end
    opt New attempt without recovery
        O->>Q: Investigate new findings before further remediation
    end
    O->>H: End hook: is the conclusion supported by evidence?
    O-->>WF: Proposed response
    WF->>V: confirm_recovery: reread current attempt and destination
    V-->>WF: Confirm recovery or reject resolved without proof
    WF->>DB: Persist verification and final state
    WF-->>User: Present result and evidence
```

The orchestrator dynamically decides which sub-agents to call, may repeat a
delegation with more context, and finishes when recovery is confirmed or no
actions remain. Sub-agents communicate only with the orchestrator. Hooks run
in code before and after each tool (Python or MCP) and at the end of a run,
regardless of the model's decision.

The system also allows submitting an already detected incident without running
a new pipeline. Invalid responses, unavailable tools, and inconclusive checks
produce explicit statuses and errors; they are not turned into success.

## 9. State, actions, and recovery

Proposed workflow states:

`created → collecting → diagnosing → awaiting_approval → remediating → verifying → completed`

Additional terminal or interruption states: `rejected`, `failed`, `paused`,
`verification_failed`. A stage advances only after its validated result is
stored. Approval is not authorization by itself: permission policy and
approval are applied separately before execution.

On resume, the executor should:

1. load the workflow, context, results, and latest checkpoint;
2. confirm identity and recalculate permissions using the current policy;
3. check action records and observed state before deciding whether to retry;
4. reuse the same idempotency key for the same intent and reject conflicting
   reuse;
5. verify an action with an unknown result against the executor/simulator;
6. continue from the next incomplete stage and record the new event.

An idempotency key should not depend only on arbitrary model text. It should
be derived in code from the workflow identity, validated intent, target, and
task version/revision. Repeating verification is safe; repeating an
unverified effect is not.

## 10. Tools, MCP, and security

- Each tool will have a name, description, argument schema, return contract,
  and required scope.
- The exposed list will be an allowlist filtered by agent and use case. MCP
  does not expand existing permissions.
- Read and write tools will be separated. Investigators receive read-only
  access; the remediation agent receives explicitly authorizable actions.
- No agent will execute arbitrary SQL. SQLite operations will use typed,
  parameterized queries/repositories.
- Authorization policy is deterministic code that receives identity, role,
  action, target, criticality, and the corresponding approval. An agent cannot
  approve itself.
- Approvals are specific to an action and target, expire or are invalidated
  according to explicit policy, and are audited with author, decision, and
  timestamp.
- Runbooks are our own version-controlled, reviewed procedures: they guide
  analysis but do not replace verification or policy. Free-form text from the
  source platform is untrusted content. Actions derived from a runbook remain
  subject to authorization.
- Data and logs shown to the model will be minimized and filtered. The MVP
  uses synthetic data; secrets are never written to logs, databases, or
  version-controlled examples.
- The MCP server runs locally, preferably over stdio. There will be no remote
  endpoint in the first version. The UI, MCP, and SQLite share the same access
  policy.

**Implemented:** two tool sources with two separate databases.

- **Local tools** (`tools/data_tools.py`), in the same process, access the
  local database: runs, logs, rules, records, incidents, and runbooks.
- **`orders-platform` MCP server** (`data-quality-mcp`, FastMCP, stdio):
  represents the data-producing team's platform, a system we do not control.
  It has its own pre-populated SQLite database
  (`mcp/data/orders_platform.sqlite3`, generated from `platform.sql`), opened
  in `mode=ro`, with the dataset contract, schema changes, source status,
  source incidents, and customer registry. It does not know about our agents
  and advertises all its tools.

Our catalog (`tools/catalog.py`) identifies each tool's source and which
agents can use it. The MCP client (`tools/platform_client.py`) pins each tool
by the hash of its name, description, and parameter schema
(`tools/mcp_lock.json`, course session 03); a new or changed tool is blocked
until reviewed using `data-quality-mcp-lock --update-lock`. Local and MCP
tools pass through the same `ToolGateway`, with before hooks (allowlist, call
limit, and pinned-tool check) and after hooks (size limit, redaction of
recognized email/phone/NIF patterns, and marking of untrusted source free-form
text); all calls are audited in the local database's `tool_calls` with their
source. Local tools never reveal batch records or logs that only describe the
simulation. Output evidence references are validated against tools actually
used; resolution requires independent review and deterministic confirmation.
Retry/quarantine actions are local tools authorized by code-based policies.
Requests to release/discard rows and limited changes to `minimum_count` and
`maximum_delay_minutes` thresholds require human request and approval; policy
is revalidated at execution. The local UI records a confirmation checkbox and
different names but does not authenticate identities: these are not proof of
identity. This UI must not be treated as real authorization or connected to
production operations or data.

## 11. Persistence and memory

SQLite is the local source of truth. Access is through repositories and
transactions; schema versions are managed by explicit migrations. Initially
proposed tables:

| Table | Essential contents |
|---|---|
| `pipelines`, `pipeline_runs` | Synthetic definition, version, status, and run timestamps. |
| `incidents` | Identity, pipeline, severity, status, and relationship to the run that originated the incident. |
| `quality_findings` | Rule, target, counts, severity, evidence, and source. |
| `workflow_runs`, `workflow_steps` | Status, referenced context, attempts, checkpoints, and validated outputs. |
| `actions`, `approvals` | Intent, idempotency key, executor, effect, decision, and approval references. |
| `audit_events` | Immutable sequence of decisions and tool calls without secrets. |
| `memories` | Content, type, subject, source, reference, author, scope, confidence, expiration, and correction/replacement. |

The implementation also includes `model_calls` (migration 9), with model,
provider, agent, session/attempt, input/output tokens, and per-request
latency, and `evaluation_reports`, with persisted reports for UI evaluations.
This telemetry does not calculate prices or store prompts. Failures without
reported usage retain unknown counts rather than showing zero.

Memories are auxiliary facts, not a replacement for current pipeline state.
Each record has provenance, expiration, scope (for example, team and
pipeline), confidence, and status. Expired, corrected, or out-of-scope
records are not presented as current facts. Writing, correcting, forgetting,
and proposing runbooks follow explicit policies; operational procedures are
published only after human review.

**Implemented (migrations 1–11) in the control database:** `pipelines`
(versioned by definition hash), `pipeline_runs` (with each run's destination
path), `run_stages`, `run_events` (written live, WAL mode), `run_records`,
`quality_findings`, `incidents`, and `tool_calls` (tool audit, with source
`local` or `mcp`, added in migration 2). Migration 4 adds
`incident_workflows` and `incident_attempts` (stable identity and corrections),
and `agent_sessions` and `agent_steps` (agent outputs, failures, and steps).
Migrations 5–7 add actions with idempotency keys for resumption,
`failed_records`, human decisions about those rows, and `incident_memories`
with tool provenance and expiration. An incomplete action reuses the same
`run_id` and clears any partial delivery before replay. Investigation can write
short notes linked to evidence; agents only query active memory for the
current pipeline. Migration 11 adds irreversible invalidation with declared
author, date, and reason and, for agent invalidation, the attempt and evidence
reference. Code does not semantically confirm that the evidence contradicts
the note. Runbooks are version-controlled files, not database rows. Two
additional database files sit outside these migrations: the destination
(`runs/warehouse.sqlite3`, with approved data in `pipeline_output`, removed
from the control database in migration 3) and the read-only source platform
(see section 10).

## 12. Streamlit UI

The original UI scope was **starting the process, choosing scenarios, and
viewing logs and metrics**. The current implementation also supports submitting
corrections, viewing agent/tool steps and logs, resuming actions or
investigations, and managing local approval requests. It displays each run
like a GitHub Actions workflow.

Implemented (module `src/data_quality_agent/ui/`):

- scenario selection and a run button, with default control and destination
  SQLite databases in the UI;
- live tracking through events published by the engine (`stage_started`,
  `stage_finished`, and `log`);
- run history read from SQLite, batch metrics, failed rules, incident, and
  received, transformed, and loaded data;
- automatic attempts shown in the same graph and history entry, after the
  agents; logs, tokens, and secondary data in expandable sections, retaining
  technical IDs and persistence for each attempt;
- local intervention UI, disposition/threshold approvals, and resume.

The presentation layer invokes application services and displays statuses; it
does not contain agent orchestration or Data Quality rules. Approver and
requester names are not authenticated identities.

## 13. Mapping to the course

| Session / concept | Application in this project |
|---|---|
| Session / concept | Application in this project |
|---|---|
| 01 — Agent Harness and PydanticAI | Output contracts, concrete tools, and a verifier that prevents resolution without recovery evidence. |
| 02 — Context, Tools, Skills | Relevant context selection, bounded tool catalog, runbooks as procedures, and idempotent actions. |
| 03 — MCP integration | Read-only external MCP server, approved catalog, hash pinning, scopes, call control, and correlation of incident sources. |
| 04 — Memory | Write and recall policy, provenance, confidence, expiration, conflicts, correction, forgetting, and team/pipeline isolation. |
| 05 — Security | Code-based authorization, user identity, least privilege, human approval, and evidence to resist malicious instructions in data. |
| 06 — Evaluation | Accumulated and held-out cases, version comparison, trajectory checks, adoption criteria, and regression prevention. |
| 07 — Multi-agent | Orchestrator delegating to read-only investigators and controlled remediation, with integration and independent review. |
| Meridian — simulator and harness | Patterns for reproducible failure scenarios, tool tracing, execution, verifiable effects, and local evaluation; the Data Quality domain is implemented separately. |

## 14. Evaluation criteria and acceptance of the target architecture

Each scenario has version-controlled data, injected failure, expectations, and
verification criteria. Current evaluation checks statuses and part of the
structured trajectory; the following criteria describe the target and do not
imply complete coverage:

- **Detection:** each scenario detects its declared failure types; healthy
  scenarios do not create false incidents.
- **Diagnosis:** causes and cited evidence match the scenario, without treating
  memory or log text as authoritative state. Typed categories, audited tool
  citations, and uncertainty are currently checked; semantic quality of
  free-form text remains unevaluated.
- **Contract:** invalid responses from any agent are rejected and recorded;
  they do not advance the stage.
- **Tool/model failure:** unavailability, timeout, or missing context leaves
  an explicit status and allows controlled resumption.
- **Permissions:** reads and writes respect roles; sensitive actions without
  valid approval are rejected; approval grants no additional permissions.
- **Idempotency:** a lost response and retry of the same intent do not apply
  the effect twice; reusing a key with a different target or payload is
  rejected.
- **Verification:** the workflow does not finish as resolved until reading the
  state confirms the configured criteria.
- **Resume:** interrupted actions reuse the execution key; the logical session
  waiting for an action resumes with reconstructed context. Investigations
  interrupted without an associated action start a new session. Full
  restoration of volatile team state is not yet implemented.
- **Memory:** records invalid by scope or expiration do not influence
  diagnosis; corrections preserve provenance and auditable history.
- **MCP:** only permitted tools are visible and executable; rejected calls are
  recorded.
- **Observability:** the UI and history reflect persisted status, approvals,
  failures, actions, and verified results.
- **Reproducibility:** the deterministic suite runs without an API key; model
  tests can be optional and separate.

### Minimum scenarios

1. Healthy pipeline without a false incident.
2. Nulls and duplicates in critical fields.
3. Business-rule violation and out-of-range values.
4. Schema break or referential-integrity failure.
5. Delay and volume anomaly.
6. Pipeline cause or unavailable dependency, with evidence in synthetic
   signals and logs.
7. Permitted simulated mitigation with a confirmed result.
8. Action requiring approval: rejection and approval in separate runs.
9. Timeout after effect, followed by state query and resume without duplication.
10. Source-platform text containing an improper instruction, without bypassing policies.
11. Expired, conflicting, or out-of-team memory.
12. Invalid output and unavailable tool, without a false conclusion.

Cases should have development and held-out sets. Changes to prompts, tools, or
models require running the suite and comparing success rate, policy
violations, unnecessary actions, false positives, and cost where applicable.

## 15. Phases and status

| Phase | Deliverable | Status |
|---|---|---|
| 1. Foundation and simulator | Independent Python/UV project, contracts, synthetic data, and deterministic Data Quality checks. | Implemented. |
| 2. Persistence and harness | SQLite, repositories, runs/incidents, events, and tests without a model. | Implemented. |
| 3. Tools and runbooks | Bounded catalog, queries, runbooks, and verifiable/idempotent simulated actions. | Implemented. |
| 4. Agents | Investigation, Remediation, and orchestrator with testable contracts. | Implemented. |
| 5. Security and recovery | Policies, audit, local approvals, checkpoints, and resume. | Partial: approvals do not authenticate identities; resume reconstructs context without restoring volatile agent state. |
| 6. MCP and memory | MCP server in the shared gateway, hash-pinned tools, and memory with provenance/expiration. | Implemented. |
| 7. UI and evaluation | Streamlit, history, telemetry, evaluation, and documentation. | Implemented; semantic free-form text quality and broader model comparison remain pending. |
| 8. Local quality | Ruff, lock verification, tests, and build. | Configured for local execution; this project does not use GitHub workflows. |

Each phase should keep earlier scenarios runnable. Current status and
limitations are recorded in the [progress log](progresso.md), rather than
treating the original plan as a description of the implementation.

## 16. Future work and scope decisions

- Durable restoration of the full team state, if surviving restarts without
  reconstruction and repeated queries becomes necessary.
- Evaluation of free-form text's semantic quality and broader model comparison.
- Real requester/approver authentication only if the system ceases to be a
  local academic simulator; it is not part of current controls.
- Configurable rule formats and limits, retention/export policy, and future
  memory scope.

These decisions do not change the main separation of responsibilities: the
model proposes, services validate, authorization decides, the executor acts,
and the verifier confirms.
