# Brigade Harness

A **local AI agent runtime console**. You give it a goal; the agent loops through tools until it is done, while the web UI lets you watch and intervene.

Brigade brings together capabilities from three upstream projects: pstack's playbooks, brainmaxxing's memory vault, and noodle's scheduling engine. It is not a chat window — it is a control surface for a running agent.

> **Status.** v2 (the Harness-style console on port 3080) is the active codebase; v1 (port 8765) is frozen as a rollback baseline. S0 (hardening) and S1 (data foundation) are complete: sessions, schedules, and workspaces carry `owner_id` / `added_by`, the schema is at v2, a verified idempotent migration has run, and the identity data layer is in place. **S2 (authentication and ownership enforcement) is next — the 74 endpoints are still unauthenticated.** The product is moving from a single-user local tool to a small-team tool for 3–5 people.

---

## Quick start

```bash
# Python 3.13 + a virtual environment (venv is not committed)
python3 -m venv venv
venv/bin/pip install -r harness/requirements.txt

cd harness
./启动Harness.sh          # localhost only → http://127.0.0.1:3080
./启动Harness.sh lan      # LAN access for devices on the same Wi-Fi
Ctrl+C                    # stop
```

The launcher scripts have Chinese names: `启动Harness.sh` means "start Harness", and `lan` enables LAN mode. On startup the terminal prints a banner showing the access URL, exposure scope, member count, and whether script execution is enabled.

> ⚠️ **There is no login or authentication yet.** Anyone who can reach the port can read/write files and execute tools. Do not expose this to the public internet. LAN mode is for trusted, same-network use — turn it off when you are done.

Run the full regression suite (9 suites, 251 assertions):

```bash
cd harness && ./回归.sh
```

---

## What it does

- **Parallel sessions** — a session sidebar with live status; running tasks show the current round, step, and tool.
- **Tool call cards** — overview / arguments / result / schema / timing, with an approval overlay for sensitive tools.
- **Four modes** — Standard, Handyman, Plan (read-only), and Chat (no tools).
- **Drop-in assets** — put skills, agents, MCP configs, playbooks, commands, hooks, or whole Claude plugins under `workspace/` and reload capabilities; no restart needed.
- **Playbook management** — create, edit, search, and try runs from the UI. Ships with 24 playbooks, 95 skills, and 16 engineering principles.
- **Memory loop** — structured reflections are written after each task and injected back into the next one.
- **Scheduling** — daily, weekly, interval, cron, and one-shot triggers with an in-process scheduler.
- **Cost and budget** — token accounting, per-task budget cut-off, git worktree isolation, and NDJSON event logs.
- **Two LLM providers** — OpenAI-compatible endpoints (DeepSeek / Ollama / vLLM) and Anthropic Messages API, switchable in settings.
- **Automatic playbook matching** — the router picks a playbook from the goal, with a keyword fallback.
- **Reversible edits** — preview the diff before `write_file`, then undo it from the UI.
- **Answer cache** — identical prompts against the same git HEAD / dirty state reuse the previous result.

### Hardened boundaries (Sprint 0 / "H0")

| Switch | Default | Effect |
|---|---|---|
| Interpreter execution | **Off** | `python3 x.py`, `pytest`, `node x.js`, `npm test` and similar "run this script" calls are rejected, with instructions on how to enable them |
| Non-loopback binding | **Requires confirmation** | Setting `HARNESS_HOST=0.0.0.0` directly is refused; use `./启动Harness.sh lan` |
| Single instance | **Mutually exclusive** | One process may own a `.runtime/` directory; a second one is refused with the owning PID, preventing `sessions.json` overwrites |
| Workspace paths | **Allowlisted** | `/`, `/Users`, `~`, system directories, and first-level directories cannot be added as agent workspaces |

### Data foundation (Sprint 1)

- `owner_id` on sessions and schedules, `added_by` / `shared` on workspaces. Schema version 2.
- `migrate.py` — offline rehearsal on a copy, count checks, full backup, byte-for-byte rollback, idempotent re-runs.
- Rolling snapshots (20) plus `.corrupt.<ts>` preservation and recovery.
- Identity data layer in `.runtime/auth.json`: salted password hash, ticket signing key, member directory. **No endpoint enforces it yet.**
- Five-count migration proof: sessions 15→15, tasks 15→15, cost records 48→48, workspaces 0→0, schedules 0→0.

---

## Architecture

### Layered view

![Brigade Harness layered architecture](docs/architecture-layered.svg)

```mermaid
flowchart TB
    UI["Web SPA<br/>web/"]
    API["FastAPI router<br/>api/routes.py · 74 endpoints"]
    APP["app.py<br/>assembly · startup guards · banner"]
    CTX["Context<br/>dependency injection"]

    subgraph MOD["9 independent modules — no cross-imports"]
        AUTH["auth<br/>password · tickets · members"]
        CAP["capabilities<br/>skills · playbooks · plugins"]
        BRAIN["brain<br/>memory · principles · reflection"]
        TOOLS["tools<br/>builtin · MCP · registry"]
        ORC["orchestration<br/>orders · worktree · cost"]
        MKT["marketplace<br/>catalog · install"]
        SESS["sessions<br/>sessions · tasks · approvals"]
        LOOP["loop<br/>agent loop · subagents"]
        SCHED["scheduling<br/>cron · triggers"]
    end

    CORE["core/ — the only shared layer<br/>models · events · protocols · config · llm · util"]
    RT[".runtime/<br/>sessions · tasks · approvals · events · cost"]
    WS["workspace/<br/>skills · playbooks · agents · mcp · plugins · brain"]

    UI -->|"HTTP + SSE"| API
    APP -->|"builds"| CTX
    API -->|"uses"| CTX
    CTX -.-> AUTH
    CTX -.-> CAP
    CTX -.-> BRAIN
    CTX -.-> TOOLS
    CTX -.-> ORC
    CTX -.-> MKT
    CTX -.-> SESS
    CTX -.-> LOOP
    CTX -.-> SCHED
    API -->|"task lifecycle"| LOOP
    API -->|"queries"| SESS
    MOD --> CORE
    CAP --> WS
    BRAIN --> WS
    CORE -->|"atomic writes"| RT
```


The frontend never touches the filesystem. Everything goes through FastAPI, and every module receives its collaborators from a single `Context` assembled at startup. Modules never import one another — they only import `core`.

### How one task runs

![How one Brigade Harness task runs](docs/architecture-runtime.svg)

The agent loop is a state machine driven by events. Sensitive tools pause at an approval gate; every round emits events that the UI renders as cards, and the same events are mirrored to an NDJSON log.

**Two rules worth remembering:**

1. **Dependency inversion** — `app.py` builds one `Context`; modules receive `ctx.capabilities`, `ctx.tools`, `ctx.sessions`, etc. A module can be replaced by swapping the object returned from its `create(ctx)` factory.
2. **Files are the truth** — sessions, tasks, approvals, cost, and notes are plain JSON/Markdown under `.runtime/` and `workspace/`. All writes go through `core.util.atomic_write_json`.

---

## Documentation

Most design documents are in Chinese. This README and the handover guide are the English starting points.

| Document | What it covers |
|---|---|
| [使用说明.md](使用说明.md) | User guide: startup, LAN access, the four security switches |
| [产品路线图与迭代规划-v1.0.md](产品路线图与迭代规划-v1.0.md) | Roadmap: sequencing, prioritization, release gates, explicit non-goals |
| [路线图可视化.html](路线图可视化.html) | Visual roadmap: Gantt chart, metrics, RICE ranking (open in a browser) |
| [PRD-多人可用版-v1.0.md](PRD-多人可用版-v1.0.md) | Requirements: FR-01–20, permission matrix, exception handling |
| [交接手册.md](交接手册.md) | Handover guide: code map, command reference, pitfalls, next steps |
| [功能覆盖度报告.md](功能覆盖度报告.md) | Coverage compared with the three upstream repositories |
| [S1-迁移报告-2026-12-01.md](S1-迁移报告-2026-12-01.md) | Data-migration report for the multi-user schema change |
| [设计评审-unslop.md](设计评审-unslop.md) | Design review notes |

Architecture documents live in `harness/specs/`: `00-架构重设计.md` explains design trade-offs, `01-黄金契约.md` is the module contract, and `02-*.md` are the eight module task briefs.

---

## Repository layout

```
brigade/
├── harness/          v2 console — active development (9 decoupled modules)
├── backend/ + web/   v1 workbench — frozen, port 8765
├── workspace/        Your assets: skills, playbooks, brain, mcp, plugins, projects
├── tests/            v1 test scripts
├── venv/             Virtual environment (not committed)
└── *.md              Product and design documentation
```

Modules under `harness/modules/` never import each other. They depend only on `harness/core/` and receive collaborators through a `Context` object assembled in `harness/app.py`.

---

## Security and privacy

This repository contains **no API keys and no runtime data**. `workspace/config.yaml`, `harness/workspace/`, `.runtime/`, and `venv/` are all ignored by Git. Any `sk-...` strings in the repository are synthetic test fixtures under `harness/tests/`, not real credentials.

Brigade is designed as a tool for **trusted local or LAN collaboration**, not as a multi-tenant service. It deliberately does not provide:

- strong isolation between malicious users,
- public-internet hardening (WAF, rate limiting, TLS),
- container or sandbox-level isolation.

When interpreter execution is enabled, the agent can still run arbitrary code on your machine. Do not load untrusted playbooks, keep sensitive tools behind approval, and disable LAN mode when you are done.

---

## Roadmap

The active plan moves through four stages: **H0 Harden** (done) → **v2.1 Trustworthy** (identity enforcement, ownership isolation, audit) → **v2.2 Usable** (onboarding, readable errors, recovery) → **v2.3 Resilient** (predictable cost, self-healing) → **v3.x** (only if explicit triggers fire). See [产品路线图与迭代规划-v1.0.md](产品路线图与迭代规划-v1.0.md) for gates, trade-offs, and the list of things deliberately left undone.
