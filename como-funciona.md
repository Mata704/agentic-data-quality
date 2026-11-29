# How the project works

This guide explains the idea in simple terms. Most of the workflow described
below **is still planned**. For the actual project status, see the
[progress log](progresso.md).

## 1. What is the idea?

Imagine a company that receives a list of orders every day. Before using these
data in reports, it is important to check whether they are correct:

- Does every order have a customer?
- Are any orders duplicated?
- Are the values within the expected ranges?
- Did the data arrive on time?

The project simulates a **data ingestion pipeline** using synthetic data: it
accepts a JSON batch, transforms the records, checks their quality, and loads
approved data into SQLite. When a problem occurs, future agents are intended
to intervene **mid-pipeline**, before loading, to investigate and request
actions. The pipeline does not proceed just because an agent says everything
is fine.

## 2. Overview

The following diagram shows the **intended workflow**, not what is already
fully implemented:

```mermaid
flowchart TD
    A[User chooses a scenario] --> B{How does it start?}
    B -- Run scenario --> T[Ingest JSON batch]
    B -- Report incident --> F[Record incident and evidence]
    T --> U{Ingestion complete?}
    U -- No --> F
    U -- Yes --> W[Transform and normalize records]
    W --> C[Deterministic Data Quality checks]
    C --> D{Problem found?}
    D -- No --> LOAD[Load approved data into SQLite destination]
    LOAD --> V{Load confirmed?}
    V -- Yes --> E[Present confirmed result]
    V -- No --> S[Keep problem unresolved and show reason]
    D -- Yes: block load --> F
    F --> G

    subgraph AG[Agent intervention]
        G((Orquestrador))
        G <-->|task / evidence| QA[Sub-agent<br/>Investigation: quality and diagnosis]
        G <-->|task / action request| RM[Sub-agent<br/>Remediation]
    end

    subgraph TL[Tool layer - controlled by code hooks]
        HB{Before-tool hook:<br/>tool allowed for this agent<br/>and policy satisfied?}
        TP[Local tools - local SQLite database:<br/>runs, logs, rules, records, incidents, runbooks]
        MCP[MCP server - read-only source platform:<br/>contract, schema changes, source status, customers]
        HA[After-tool hook:<br/>audit and guardrails]
    end

    QA -->|tool call| HB
    RM -->|action request| HB
    HB -- Allowed query --> TP
    HB -- Allowed query --> MCP
    TP --> HA
    MCP --> HA
    HA -->|verified result| AG
    HB -- Rejected --> K[Reject and return reason to agent]
    K --> AG

    HB -- Allowed action --> L{Human approval required?}
    L -- Yes --> M{Does the person approve?}
    M -- No --> N[Do not execute; record decision and inform orchestrator]
    N --> G
    M -- Yes --> O[Execute simulated action through a local tool]
    L -- No --> O
    O --> HA
    O --> P[Repetir as etapas afetadas e o bloco de Data Quality]
    P -->|new evidence| G
    G --> HF{End-of-run hook:<br/>is there evidence for the conclusion?}
    HF -- No --> G
    HF -- Yes --> Q{Quality and delivery confirmed by code?}
    Q -- Yes --> E
    Q -- No, no further options --> S
```

Agents **never access** the data, SQLite databases, or simulator directly:
everything goes through tools. All tool calls also pass through **hooks**,
which are code-based checks that always run, whatever the model decides.

There are **three databases with different roles**:

| | Destination | Control database | Source platform (via MCP) |
|---|---|---|---|
| What it is | The "data warehouse" that receives the data | What our pipeline records about itself | A system owned by the team that sends the orders |
| Control | Only the load stage writes, and only approved data | Ours: we read and write | Not ours: it already contains data and we only query it |
| Examples | Approved orders | Runs, logs, failed rules, incidents, audit records | Dataset contract, announced schema changes, source status, source incidents, customer registry |

The orchestrator **does not follow a fixed sequence**. It acts as a
coordinator: it receives the incident, decides which sub-agents to call,
receives their results, and chooses the next step. It starts with Investigation
and consults Remediation; it may request a focused investigation when evidence
is missing or after new findings.

```mermaid
flowchart LR
    I[Incident] --> O((Orchestrator))
    O --> QA[Investigation]
    QA -- findings and causes --> O
    O --> RM[Remediation]
    RM -- action or missing evidence --> O
    O -- focused question --> QA
    O --> R[Final deterministic verification]
```

This is a typical workflow, not a mandatory sequence. Sub-agents **communicate
only with the orchestrator**; they do not call one another.

### What happens during a tool call

```mermaid
sequenceDiagram
    participant SA as Sub-agent
    participant HB as Before-tool hook
    participant T as Local tool or MCP tool
    participant HA as After-tool hook
    participant DB as Audit (local database)

    SA->>HB: Request tool X with these arguments
    alt Tool not allowed or invalid arguments
        HB->>DB: Record rejection and reason
        HB-->>SA: Rejected, with reason
    else Allowed
        HB->>T: Execute with the user's identity
        T-->>HA: Resultado
        HA->>DB: Record call, arguments, and result
        HA-->>SA: Result filtered by guardrails
    end
```

| Hook | When it runs | What it checks |
|---|---|---|
| Before-tool | Before each call | Is the tool on this agent's allowlist? If it is MCP, has its description been reviewed? Are the budget and arguments valid? Does the action policy allow it to run? |
| After-tool | After each call | Records the call and applies guardrails to results and errors: redaction of recognized email, phone, and NIF patterns, size limit, and marking of untrusted content. |
| End-of-run | Before the final response | Is the conclusion supported by tool evidence? Recovery is accepted only if revalidation confirms it. |

Each sub-agent has access only to the local and MCP tools it needs, as defined
in the `TOOLS` list in its `harness/` file. **The query tools and two automatic
actions already exist.** No tool returns batch records to agents: only rules,
counts, row positions, profiles, and logs.

| Sub-agent | Local tools (what happened in the pipeline) | MCP tools (what the source reports) | Status |
|---|---|---|---|
| Investigation | Rules, findings, profile, summary, logs, history, comparison with last success, incident, runbook, and memory. | Contract, schema changes, source status, and source incidents. | Available |
| Remediation | Incident and runbook; `retry_ingestion` schedules a new read, and `quarantine_failed_records` holds a small number of invalid records. | Source status and source incidents. | Available; action policy is checked in code |
| Orchestrator | No data tools; receives a short incident summary and delegates. | — | Available |

A pipeline or tool failure must be reported as such. If the system cannot
confirm the result, it must not say the problem is resolved.

## 3. What is intended to happen, step by step?

### Step 1 — Choose a scenario

The user can provide a local JSON file and choose a scenario, or use the
bundled synthetic data. Example scenarios:

- normal run;
- duplicate orders;
- missing data;
- source service unavailable.

Starting an investigation from an already detected incident, without running a
new pipeline, is also planned.

### Step 2 — Run and validate the data

The simulator reads the data, performs a simple transformation (normalizing
the `status` text), and sends the batch through a separate set of deterministic
rules. These checks do not use AI; they validate data against explicit
criteria.

If all rules pass, the data is loaded into SQLite and read back to confirm the
load. If problems are found, the data **does not reach the destination**: the
pipeline is blocked at the point where agents are intended to intervene.

If the source is unavailable, the run fails and quality checks are marked as
not run, rather than shown as passing.

### Step 3 — Store and investigate the incident

Each run is stored in SQLite: stages, logs, received and transformed batch,
each rule's result, and the incident. Agents can query this context through
tools, including from another process. The **orchestrator**, which coordinates
the work, manages a team of specialist **sub-agents**:

| Sub-agent | What it should do |
|---|---|
| Investigation | Combine quality analysis with logs, history, and source context; explain causes and uncertainty. |
| Remediation | Request an allowed simulated action when sufficient information is available. |

How the orchestrator manages these sub-agents:

1. **Requests the initial investigation.** Investigation analyzes the current attempt.
2. **Delegates specific tasks.** Each sub-agent receives only its task, the
   necessary evidence, and the tools it is allowed to use.
3. **Consults Remediation.** It recommends an action, a human correction, or
   missing evidence, with a specific question for Investigation.
4. **Combines and evaluates results.** If evidence is missing or conclusions
   conflict, it delegates again with more precise questions.
5. **Tracks progress.** After a failed action, it investigates the new findings.
   Code blocks repeated tasks and further delegations after two without progress.
   Recovery is confirmed in code, without a reviewer agent.

The orchestrator does not execute actions or change data directly.
Investigation sub-agents only query information. Even when the orchestrator
decides to proceed, permissions, approvals, and the Data Quality checks
continue to be verified in code.

### Step 4 — Use tools, MCP, and hooks

Sub-agents use **tools** to obtain information, such as querying pipeline
results or reading a runbook. A **runbook** is a documented procedure that
suggests how to investigate or handle a problem.

- **Local tools:** project functions that only read the local database and
  return limited information at a time (rules, affected row positions,
  metrics, logs, stage status), with references to the evidence used.
- **Runbooks:** version-controlled files with signals, investigation steps,
  causes, and possible remediation, associated with each rule type.
- **MCP server:** represents the data-sending team's platform, a system we do
  not control that already has its own read-only SQLite data. It answers
  questions such as "what is this dataset's contract?", "was a schema change
  announced?", "is the source having problems?", or "does this customer exist?"
- **Hooks:** code-based checks that run before and after each tool and at the
  end of each run (see the table in section 2). Tools perform their functions;
  controls are implemented in hooks, as in course session 05.

The MCP server does not know about our agents; we decide which agent can use
reviewed and pinned by hash (course session 03); if it changes, it is blocked.
An MCP tool passes through the same hooks as a local tool, and all calls,
including blocked ones, are recorded in the local database. **The query tools,
runbooks, MCP server, and before/after-tool hooks already exist.** Agents
already validate outputs and reject references not observed in tool results;
resolution requires verified quality and delivery.

### Step 5 — Decide whether action is possible

The remediation agent can request an automatic retry or quarantine. In code,
the service checks the run type/status, retry budget, source status or
quarantine limit, and pipeline rules. Both actions are scheduled in the
background and the logical session waits. Human approval is not used to bypass
these policies.

Releasing or discarding a failed row follows a different workflow: one person
creates a request in the UI and another person decides. On approval, the
service rechecks that the row is still `held` and only changes its disposition
in the `failed_records` table; the row is not loaded into the warehouse. The
local UI has no authentication: names and the confirmation checkbox are
declarations, not proof of identity.

The same UI allows a limited change request for general thresholds:
`minimum_count` from 1 to 1000 or `maximum_delay_minutes` from 0 to 1440.
Another decision-maker approves it; policy revalidates the rule, range, and
previous value. The change creates a new version for future runs and does not
rewrite rules in saved attempts. Row-level rules cannot be changed and rules
cannot be disabled.

### Step 6 — Confirm the result

After a retry or quarantine, the deterministic pipeline runs again and the same
Data Quality checks must pass before data is loaded. Recovery requires success,
passing quality, no findings, and data read back from the destination that
matches the approved data. It does not depend on a model's opinion. After the
orchestrator returns, before persisting the final result and displaying it in
the UI, the service rereads that evidence and confirms the response. The
`verification` step records the proposed and confirmed statuses. A `resolved`
proposal without recovery is rejected, and the investigation receives an
explicit error rather than being marked resolved.

If the action fails, the data remain incorrect, or the effect cannot be
confirmed, the problem remains unresolved.

When the result arrives, the service resumes the same logical session with its
stored history and actions. If Data Quality fails again, Investigation analyzes
the new findings before Remediation chooses the next step. To avoid loops, a
session allows at most three automatic actions; without recovery, it ends
unresolved and requests human review. The accumulated quarantine in that
session must also stay within the allowed fraction of the initial batch.

### Step 7 — Display and retain history

The Streamlit UI starts the process, lets users choose a scenario, and shows
logs and metrics. It displays each run as a sequence of stages: queued stages,
the current stage in yellow, and completed, failed, or skipped stages, each
with its logs. **This part already exists.**

Run history is already read from SQLite. The intervention view also shows
agent steps and tools used. Investigations and correction attempts for the
same incident are stored in the control database.

The UI is organized into **Runs**, **Evaluations**, and **Observability**. It
supports uploading/pasting a custom batch, correcting incidents, managing the
planned approval requests, and viewing memory. Logs can be searched and
exported per attempt; evaluations have history and per-case logs. Model
requests store input/output tokens, the model used, and latency, without
monetary costs. Unknown usage or usage from before measurement is marked as
unknown, never invented.

Retries and quarantines created by agents appear as a continuation of the same
graph after the agent block, without another history entry. Logs, tokens, and
secondary data can be expanded or collapsed in their own sections. Distinct
IDs remain stored for audit/idempotency; manual corrections retain their own
entries. Shared investigations keep their steps and report associated with
the attempt where they began.

In the UI, the control database is always `runs\pipelines.sqlite3`, relative
to the working directory, with no field to choose another database.

History has no additional filters, and cards are compact. The **Clean** button
asks for confirmation and clears the control database, warehouse, and
evaluation data in the folder, also resetting the visual session. It preserves
schemas and source/example data; use it only when no runs are in progress.

If a run is interrupted, the system is intended to resume it: recover its
state, recheck permissions, and confirm whether an action already ran before
trying it again.

## 4. A complete example

**Planned scenario:** some orders appear more than once.

1. The user provides or selects a batch and starts the simulated pipeline.
2. A rule detects repeated order identifiers.
3. The pipeline blocks the load and creates an incident with the rule and
   affected records.
4. The orchestrator delegates quality and cause analysis to Investigation.
5. Investigation queries evidence and runbooks and returns its findings to the
   orchestrator. Remediation may request additional evidence; the orchestrator
   routes the focused question and returns the answer before another decision.
6. If appropriate, the orchestrator delegates preparation of an action request
   to the remediation sub-agent. Retry and quarantine run only when policy
   permits; row dispositions and threshold changes require separate requests
   and human decisions.
7. The system checks permission in code. Human approval does not replace that
   authorization.
8. If authorized, the action runs and the batch is processed and validated
   again.
9. Code checks quality and reads the data back from the destination. If the
   data pass the rules and the load is confirmed, the incident is resolved;
   otherwise, the orchestrator may try another approach or keep the load
   blocked and explain what remains unresolved.

Investigation and manual submission of a corrected batch already exist. Each
correction creates another attempt for the same incident and reruns the gate
with the original rules, without repeating synthetic failures.

## 5. How it is being developed

| Phase | What we will build | Status |
|---|---|---|
| 1. Foundation and simulator | UV project, JSON ingestion, transformation, quality checks, and SQLite loading. | **Initial implementation available**, with the intervention point pending. |
| 2. Persistence and evaluation | Store runs, incidents, and blocked context; create reproducible evaluation cases. | **Persistence and versioned cases available**, with checks for deterministic results and agent trajectories. |
| 3. Tools and runbooks | Provide queries, procedures, and verifiable simulated actions. | **Queries, runbooks, and two automatic actions available.** |
| 4. Agents | Create the orchestrator and specialist sub-agents with PydanticAI. | **Available**, with the harness in `harness/` (one file per agent), filtered tools, typed outputs, and evidence checks. |
| 5. Security and resume | Apply permissions, approvals, decision logging, and recovery after interruption. | **Allowlist, policies, approvals for dispositions/thresholds, and idempotent resume available**; real authentication remains to be done. |
| 6. MCP and memory | Integrate MCP tools and memory with provenance and expiration. | **MCP server and per-pipeline memory with provenance/expiration available.** |
| 7. UI and full evaluation | Streamlit UI to start runs, choose scenarios, and view logs and metrics; test the end-to-end workflow. | **UI and structured evaluation available**, with comparison of up to three models and development/held-out regression cases; free-form text quality evaluation remains to be done. |

Each phase is validated with tests as it is built. The more technical
description is in the [architecture proposal](proposta-arquitetura.md).

## 6. What can I try now?

Today, you can run the pipeline from the command line or Streamlit UI, provide
a local JSON file (through the CLI or UI), and follow stages and logs. Approved
batches are actually stored in SQLite. Batches with problems are blocked, and
their full context is stored in the local database. Local tools and the source
platform's MCP server can already query this context and external data.

Installation, run, and test instructions are in the [README](README.md).
Agents, incident investigation, and frontend submission of corrections by
file or pasted JSON are already available. The remediation agent can schedule
a new ingestion when the source is available, or quarantine a small number of
invalid records (up to 5%). The logical session waits without keeping agents
active and resumes when the result arrives. The new attempt runs through the
gate again. The UI also supports resuming interrupted actions or
investigations and creating approval requests for row dispositions or allowed
threshold changes. During investigation, specialists query active pipeline
memory, and Investigation can store notes with evidence/expiration. A person
can invalidate a note through the UI; Investigation can also invalidate an
active note it considers contradicted by evidence from the current attempt.
History retains the reason and source of the decision. Code checks the tool
reference, not the semantic correctness of the agent's conclusion.

The service reconstructs context from stored steps and actions, but does not
restore internal messages or volatile agent state (such as tasks, delegation
budget, or pending questions). After the process stops, recovery is manual; an
investigation without an associated action restarts in a new session. Approval
names and the checkbox are self-reported and do not authenticate users.

The project uses synthetic data. Agents use the course's OpenAI configuration
and are disabled by default: enabling them sends the context and tool-selected
queries to the remote provider.
