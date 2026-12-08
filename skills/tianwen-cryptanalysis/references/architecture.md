# Architecture

How Tianwen Agent actually schedules work, and what that implies for how you drive it.
This describes the vendored v1.0.0 source under `vendor/tianwen-agent/`.

## Execution model

The engine is **event-driven, not round-based**. There is no fixed loop of "ask every
agent, collect answers". Instead a coordinator maintains a wake queue and dispatches
work whenever a worker slot frees up.

```
operator / CLI
      |
      v
  coordinator  ------>  wake queue (prioritised, aged)
      |                      |
      |                      v
      |                 @lead  <---->  specialists (spawn / send / kill)
      |                      |
      v                      v
  SQLite ledger  <-----  shared board + memory/*.md + workspace files
      ^                      |
      |                      v
  status/report       pinned oracle (SHA-256)  -->  accept / reject
```

Consequences worth internalising:

- **Idle time is explicit.** When every agent parks and the queue is empty, the
  coordinator wakes `@lead` for a fresh planning wave. If the lead keeps returning with
  nothing, the campaign converges to `idle_converged` rather than spinning forever.
- **Work is durable.** The wake queue, board and memory live in SQLite plus files, so a
  crashed or paused campaign resumes without replaying completed work.
- **Budget is measured in calls, not seconds.** `max_model_calls` and `max_tool_calls` are
  hard ceilings. Wall-clock is a separate, independent limit.

## Wake scheduling

Wakes carry a base priority (lower means sooner) and receive bounded adjustments:

| Mechanism | Effect | Purpose |
| --- | --- | --- |
| Urgency bands | pri <= 1 never preempted by pri >= 3 | protects launch and victory signals |
| Wait aging | -1.0 priority per 3 min waiting, capped at -7.0 | prevents starvation of quiet agents |
| Peer fairness | -0.5 per wake below peer median, capped at -2.0 | spreads opportunities to under-served agents |
| Post-wake cooldown | +1.5 decaying to 0 over 120s | stops one chatty agent from re-hogging slots |

Only genuine ready-to-run waiting counts for aging — time spent while the agent was still
executing does not, so a busy agent cannot bank credit and then burst.

## Isolation modes

Assignment isolation is the main lever for avoiding correlated failure, which matters
more than raw parallelism: four agents that share an assumption will fail together.

**`standard`** — owns its directory, may read and write `shared/`, sees the full board.
Default for most workers. Use for breadth: different attack families in parallel.

**`zero_import`** — a standalone double-blind verifier. Writes only inside its own
directory, must rebuild reference implementations from the specification, and is
forbidden from importing `shared/` or teammate modules. Its purpose is to catch
convention and bit-order bugs that a solver and verifier written by the same reasoning
would share. Keep exactly one active on any serious campaign.

**`clean_room`** — a cold fresh-slate explorer. Cannot see board chatter or `shared/`
notes; receives only `shared/CHALLENGE.md` plus curated memory
(`PRIMITIVES.md`, `GRAVEYARD.md`, `ASSUMPTIONS.md`). This deliberately withholds
sunk-cost context so it can invert a shared assumption. Use after a stall, when the team
has converged on a framing that is not working.

## Four-layer memory

Memory is the mechanism that makes multi-wave search compound instead of repeat. Every
file is byte-capped and injected at wake time, so a full file never silently truncates.

| File | Holds | Visible to |
| --- | --- | --- |
| `memory/PRIMITIVES.md` | verified, reusable building blocks | all modes |
| `memory/GRAVEYARD.md` | falsified tracks, compact | all modes |
| `memory/ASSUMPTIONS.md` | unspoken modelling choices shared across tracks | all modes |
| `memory/ACTIVE_LEDGER.md` | live track state and ownership | `standard` only |

`clean_room` agents deliberately lose `ACTIVE_LEDGER.md` — that is the point.

The hygiene rule that keeps this useful: **verified results go to `PRIMITIVES.md`,
falsified ones to `GRAVEYARD.md`, and live speculative detail stays out of both.** Mixing
them lets unverified speculation get promoted to "known" by the next agent that reads it.

## Curriculum ladders

When `curriculum.enabled` is true the campaign runs staged difficulty. Each warmup stage
has `max_model_calls_share`; when that share of the total budget is spent the coordinator
advances automatically, posts a stage-advance notice, and instructs the lead to distil
verified primitives and pivot the team.

This exists because a cold start on a hard target burns budget rediscovering basic
structure. A verified warmup result is a reusable primitive that changes the final stage
from a search into a structured problem.

## Tool surface

Specialists get a deliberately narrow toolset:

| Tool | Purpose |
| --- | --- |
| `list_files`, `read_file`, `grep_files`, `write_file`, `edit_file` | workspace access, path-confined |
| `read_board`, `post_board` | shared communication; `post_board` can mention peers |
| `park_and_wait` | end the wake cleanly once assigned work is done |
| `load_skill` | pull a macro-skill contract on demand |
| `verify_oracle` | submit a witness to the pinned oracle |
| `run_shell` | local execution, only when `enable_shell` is on |
| `run_remote` | remote compute node, only when configured |
| `web_search`, `web_fetch` | literature access, only when `enable_web_search` is on |
| `spawn_agent`, `send_to_agent`, `kill_agent` | lead-only team management |
| `switch_model`, `list_agents`, `wait_for_agents` | lead-only orchestration |

`verify_oracle` is the only path to a certified result. It re-hashes the oracle every
call; a modified verifier invalidates the campaign rather than passing a tampered check.

## Transport behaviour

The model client is a pooled OpenAI-compatible streaming client built for long parallel
runs: per-worker HTTP/1.1 keep-alive sockets so one proxy reset cannot kill sibling
workers, SSE streaming so large `write_file` payloads arrive incrementally, and preserved
reasoning content across turns for cache reuse. Retries are refunded when they fail
before send, so reported call counts stay honest.

Practical implication: a campaign survives transient network faults. On repeated failures
the coordinator freezes with `network_outage` or `quota_exhausted` and **preserves the
wake queue**, so resuming later loses nothing.

## Campaign lifecycle

```
created -> running -> solved            (oracle certified)
                   -> idle_converged     (team stalled, budget may remain)
                   -> budget_exhausted   (call ceiling hit)
                   -> stopped            (wall clock or operator)
                   -> paused             (quota / network / operator)
```

`solved` is the only success state, and it is set solely by a passing oracle receipt.
Everything else is either incomplete or exhausted. Resume any non-`solved` state with
`--resume`; add budget with `--add-calls` / `--add-tools`.

## Where things live on disk

```
vendor/tianwen-agent/           engine source + .venv
runs/
  tianwen.sqlite3               ledger: campaigns, agents, board, calls, receipts
  campaigns/<campaign_id>/
    shared/CHALLENGE.md         the specification
    shared/plan.json            live task overview
    memory/*.md                 the four memory layers
    lead/, workers/<name>/      per-agent workspaces
    results/                    certified artifacts
  logs/                         detached run logs
```

Read the ledger directly for status; it costs nothing. Only the board and workspace
artifacts carry narrative, and only `results/` plus receipts carry evidence.
