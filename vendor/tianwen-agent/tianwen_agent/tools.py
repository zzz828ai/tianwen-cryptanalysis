"""Sandboxed research & verification toolbelt with strict workspace ownership and opt-in execution guards."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import subprocess
import sys
import time
from typing import Any

from .compute import RemoteComputeExecutor, parse_remote_nodes, run_local_with_rss_guard
from .curriculum import (
    get_active_stage,
    get_curriculum_stages,
    get_seeded_solver_gate,
    get_stage_by_id,
    is_curriculum_enabled,
    is_final_stage,
)
from .memory import check_memory_write_budget, memory_file_budget_meta
from .oracle import PinnedOracle
from .prompts import build_dynamic_subagent_prompt
from .skills import discover_skills, load_skill_text
from .store import TianwenStore
from .web_tools import WebResearchClient


def _validate_plan_json(content: str) -> str | None:
    """Validate `shared/plan.json` schema (`goal`, `tasks`, `threads`) and <=16 KB size."""
    raw_bytes = len(content.encode("utf-8"))
    if raw_bytes > 16384:
        return f"shared/plan.json exceeds 16,384-byte limit ({raw_bytes} bytes). Keep only goal, tasks, and 1-6 outcome threads (no live status)."
    try:
        obj = json.loads(content)
    except json.JSONDecodeError as exc:
        return f"Invalid JSON in shared/plan.json: {exc}"
    if not isinstance(obj, dict):
        return "shared/plan.json root must be a JSON object with keys 'goal', 'tasks', and 'threads'."
    goal = obj.get("goal")
    tasks = obj.get("tasks")
    threads = obj.get("threads")
    if not isinstance(goal, dict) or not str(goal.get("title") or "").strip():
        return "shared/plan.json requires `goal: {\"title\": \"...\", \"line\": \"...\"}`."
    if not isinstance(tasks, dict):
        return "shared/plan.json requires `tasks` as an object mapping each subagent name to a short task phrase."
    if not isinstance(threads, list) or not (1 <= len(threads) <= 6):
        return "shared/plan.json requires `threads` as a list of 1 to 6 outcome groups."
    for idx, th in enumerate(threads):
        if not isinstance(th, dict) or not str(th.get("title") or "").strip() or not isinstance(th.get("tasks"), list):
            return f"shared/plan.json thread[{idx}] must be an object with non-empty 'title' and 'tasks' list."
    return None


_SUBAGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,23}$")
_RESERVED_AGENT_NAMES = frozenset({"lead", "all", "coordinator", "operator", "oracle", "system", "memory", "shared", "results"})
_CLEAN_ROOM_ALLOWED_FILES = frozenset(
    {
        "shared/CHALLENGE.md",
        "memory/PRIMITIVES.md",
        "memory/GRAVEYARD.md",
        "memory/ASSUMPTIONS.md",
    }
)


def is_clean_room_allowed_relpath(rel: str, owned_dir: str) -> bool:
    """Strict whitelist for `isolation='clean_room'` so `shared/*` notes never leak active tracks."""
    norm = str(rel or "").strip().strip("/")
    own = str(owned_dir or "").strip().strip("/")
    if not norm or norm == ".":
        return True
    if own and (norm == own or norm.startswith(own + "/")):
        return True
    return norm in _CLEAN_ROOM_ALLOWED_FILES


FORBIDDEN_SHELL_PATTERNS = [
    r"WishfulCryptanalysis",
    r"dayancryptolab",
    r"\.local_[a-z0-9_]*key",
    r"\.env(?:\b|\.)",
    r"\.ssh/",
    r"ZHIPU_API_KEY",
    r"DEEPSEEK_API_KEY",
    r"MOONSHOT_API_KEY",
    r"OPENPANGU_API_KEY",
    r"OPENAI_API_KEY",
    r"ANTHROPIC_API_KEY",
    r"printenv",
    r"\benv\b\s*$",
]
_FORBIDDEN_RE = re.compile("|".join(FORBIDDEN_SHELL_PATTERNS), re.IGNORECASE)
_MENTION_RE = re.compile(r"@([a-z0-9][a-z0-9_-]{1,31})", re.IGNORECASE)
_HEREDOC_START_RE = re.compile(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?")
_SOLVER_PROC_RE = re.compile(
    r"\b(?:cadical|kissat|cryptominisat|cms|pin_diff|solve46|trail46|trail_cnf|pin46|maxddt|run_ladder|plant7|bjoin|phi_fixpoint)\b",
    re.IGNORECASE,
)


def _strip_heredocs_and_quotes(cmd: str) -> str:
    """Extract shell-level command tokens outside heredoc bodies and single/double-quoted strings."""
    shell_lines: list[str] = []
    delim: str | None = None
    for line in cmd.splitlines():
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        shell_lines.append(line)
        m = _HEREDOC_START_RE.search(line)
        if m:
            delim = m.group(1)
    joined = "\n".join(shell_lines)

    # Single-pass shell lexer so apostrophes inside "..." or backslash-newlines never corrupt quote pairing
    out: list[str] = []
    state = "unquoted"
    i = 0
    n = len(joined)
    while i < n:
        ch = joined[i]
        if state == "unquoted":
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                out.append("'")
                state = "single"
            elif ch == '"':
                out.append('"')
                state = "double"
            elif ch == "#" and (i == 0 or joined[i - 1] in " \t\n;&|("):
                while i < n and joined[i] != "\n":
                    i += 1
                continue
            else:
                out.append(ch)
        elif state == "single":
            if ch == "'":
                out.append("'")
                state = "unquoted"
        else:  # state == "double"
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                out.append('"')
                state = "unquoted"
        i += 1
    return "".join(out)


def is_detached_bg_command(cmd: str) -> bool:
    """Return True if a shell command launches a detached/backgrounded job (& or nohup)."""
    shell_only = _strip_heredocs_and_quotes(cmd)
    if re.search(r"(?:^|[\s;(])nohup\b", shell_only):
        return True
    cleaned = re.sub(r"\d*>&\d+|\d*>&-|&>>|&>", " ", shell_only)
    return bool(re.search(r"(?<![>&])&(?![>&])", cleaned))


def _count_active_heavy_solver_procs(workspace_dir: Path) -> int:
    """Count live CPU-busy (>=20% CPU) worker/solver subprocesses to prevent CPU oversubscription."""
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pcpu,command"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        return 0
    ws_str = str(workspace_dir)
    count = 0
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            cpu = float(parts[0])
        except ValueError:
            continue
        if cpu < 20.0:
            continue
        cmdline = parts[1]
        if any(skip in cmdline for skip in ("run_tianwen.py", "run_aes7r_glm53.py", "unittest", "pytest")):
            continue
        if ws_str in cmdline or _SOLVER_PROC_RE.search(cmdline):
            count += 1
    return count


def _truncate_head_tail(text: str, max_chars: int = 14000) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2 - 60
    omitted = len(text) - 2 * half
    return f"{text[:half]}\n\n... [{omitted} chars omitted] ...\n\n{text[-half:]}"


class SpecialistToolkit:
    """Per-agent tool definitions and sandboxed execution handler."""

    def __init__(
        self,
        *,
        store: TianwenStore,
        campaign_id: str,
        workspace_dir: Path,
        agent_name: str,
        role: str = "subagent",
        owned_dir: str,
        oracle: PinnedOracle | None,
        worker_python: str | None = None,
        max_concurrent_solvers: int = 14,
        enable_shell: bool = True,
        enable_web_search: bool = False,
        web_client: WebResearchClient | None = None,
        compute_cfg: dict[str, Any] | None = None,
        challenge: dict[str, Any] | None = None,
        isolation_mode: str = "standard",
        available_models: list[dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self.campaign_id = campaign_id
        self.workspace_dir = workspace_dir.resolve()
        self.agent_name = agent_name
        self.role = role
        self.owned_dir = owned_dir.strip("/")
        self.oracle = oracle
        self.worker_python = worker_python
        self.enable_shell = bool(enable_shell)
        self.compute_cfg = dict(compute_cfg or {})
        self.challenge = dict(challenge or {})
        team_cfg = self.challenge.get("team") or {}
        self.extra_skills_dir = team_cfg.get("extra_skills_dir")
        self.isolation_mode = str(isolation_mode or "standard").strip().lower()
        self.available_models = list(available_models or [])
        self.is_lead = self.role == "lead"
        self.is_zero_import = self.isolation_mode == "zero_import"
        self.is_clean_room = self.isolation_mode == "clean_room"
        local_cfg = self.compute_cfg.get("local") or {}
        self.max_concurrent_solvers = int(local_cfg.get("max_concurrent_solvers", max_concurrent_solvers))
        self.max_local_rss_gb = float(local_cfg.get("max_shell_rss_gb", 8.0))
        remote_nodes = parse_remote_nodes(self.compute_cfg)
        self.remote_executor = (
            RemoteComputeExecutor(
                campaign_id=self.campaign_id,
                workspace_dir=self.workspace_dir,
                nodes=remote_nodes,
            )
            if remote_nodes
            else None
        )
        self.enable_web_search = bool(enable_web_search) and not self.is_clean_room
        self.web_client = web_client or (WebResearchClient() if self.enable_web_search else None)
        self.posted_this_wake = False
        self.parked_this_wake = False
        self.park_summary = ""
        self.current_wake_num = 0
        self.current_turn_num = 0
        self.wrapup_only = False

    def tool_definitions(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "List files and directories inside the campaign workspace.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative directory path inside workspace (default '.')."},
                            "max_depth": {"type": "integer", "description": "Max recursion depth (default 3)."},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file inside the campaign workspace (yours, shared/, memory/, or any peer's workers/*/).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative path inside workspace."},
                            "start_line": {"type": "integer", "description": "1-based inclusive start line (default 1)."},
                            "end_line": {"type": "integer", "description": "1-based inclusive end line (default 300)."},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "grep_files",
                    "description": "Search text/regex across files in the campaign workspace.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string", "description": "Regex pattern to search for."},
                            "path": {"type": "string", "description": "Relative subdir or file (default '.')."},
                        },
                        "required": ["pattern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": (
                        f"Create or overwrite a file inside {self.owned_dir}/, memory/*.md (4-layer memory), shared/, or results/FINAL_VERIFIED_REPORT.md."
                        if self.is_lead
                        else (
                            f"Create or overwrite a file strictly inside your standalone directory ({self.owned_dir}/) "
                            "(or results/FINAL_VERIFIED_REPORT.md once verify_oracle passes on the final target)."
                            if self.is_zero_import
                            else (
                                f"Create or overwrite a file strictly inside your clean-room directory ({self.owned_dir}/)."
                                if self.is_clean_room
                                else f"Create or overwrite a file inside your owned directory ({self.owned_dir}/) or shared/."
                            )
                        )
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative file path inside workspace."},
                            "content": {"type": "string", "description": "Full text content to write."},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": (
                        f"Replace an exact target substring in an existing file inside {self.owned_dir}/, memory/, or shared/."
                        if self.is_lead
                        else (
                            f"Replace an exact target substring in an existing file inside {self.owned_dir}/."
                            if (self.is_zero_import or self.is_clean_room)
                            else f"Replace an exact target substring in an existing file inside {self.owned_dir}/ or shared/."
                        )
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative file path inside workspace."},
                            "target": {"type": "string", "description": "Exact substring to replace."},
                            "replacement": {"type": "string", "description": "Replacement text."},
                        },
                        "required": ["path", "target", "replacement"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_board",
                    "description": "Read messages posted on the shared team message board.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "since_seq": {"type": "integer", "description": "Return messages with seq > since_seq (default 0)."},
                            "limit": {"type": "integer", "description": "Max messages to return (default 30)."},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "post_board",
                    "description": "Post a concrete, code-backed message to the shared board. Mentioning @peer wakes that agent immediately.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "body": {"type": "string", "description": "Markdown message body (may include @peer mentions)."},
                            "mentions": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional explicit list of agent names to wake (e.g. ['lead', 'verifier']).",
                            },
                            "kind": {
                                "type": "string",
                                "enum": ["update", "breakthrough", "audit", "question", "bridge", "redteam", "final"],
                                "description": "Message category.",
                            },
                        },
                        "required": ["body"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "park_and_wait",
                    "description": "Cleanly park in waiting state (0 cost) after checkpointing notes and posting updates, until woken again.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "summary": {"type": "string", "description": "1-2 sentence summary of what you completed and what you are waiting on."},
                        },
                        "required": ["summary"],
                    },
                },
            },
        ]

        skill_names = sorted(discover_skills(role=self.role, extra_skills_dir=self.extra_skills_dir).keys())
        if skill_names:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "load_skill",
                        "description": "Load a concise macro methodological skill on demand (progressive disclosure).",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "name": {
                                    "type": "string",
                                    "enum": skill_names,
                                    "description": "Name of the macro skill to load.",
                                }
                            },
                            "required": ["name"],
                        },
                    },
                }
            )
        if self.enable_shell:
            local_desc = (
                f"Execute a lightweight shell command on the LOCAL control-plane workstation inside the campaign workspace "
                f"(HARD RSS memory limit = {self.max_local_rss_gb:g} GB — exceeding it kills the job immediately to prevent host freezes!). "
                + (
                    f"Use `run_remote` ({', '.join(self.remote_executor.node_names())}) for ALL heavy multi-threaded compiled/SAT/search jobs!"
                    if self.remote_executor is not None
                    else "Has C++17 compiler (-O3 -march=native -std=c++17 -pthread) and python3."
                )
            )
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "run_shell",
                        "description": local_desc,
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "command": {"type": "string", "description": "Shell command to run locally."},
                                "cwd": {"type": "string", "description": "Optional relative working directory inside workspace (default '.')."},
                                "timeout_seconds": {"type": "integer", "description": "Timeout in seconds (1..300, default 120)."},
                            },
                            "required": ["command"],
                        },
                    },
                }
            )
        if self.remote_executor is not None:
            node_list = self.remote_executor.node_names()
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "run_remote",
                        "description": (
                            f"Sync local workspace source files and execute a heavy C++/Python/SAT/DP/MITM job on a dedicated "
                            f"high-memory, high-core remote compute server ({', '.join(node_list)}). "
                            f"Runs inside an isolated remote campaign sandbox with automatic TMPDIR redirection, RSS guard, and cleanup."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "node": {
                                    "type": "string",
                                    "enum": node_list,
                                    "description": f"Target remote compute node (default '{node_list[0]}').",
                                },
                                "command": {
                                    "type": "string",
                                    "description": "Shell command to execute inside the remote campaign workspace (compile fresh x86_64 binaries remotely!).",
                                },
                                "cwd": {
                                    "type": "string",
                                    "description": "Optional relative working directory inside remote campaign workspace (default '.').",
                                },
                                "sync_paths": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": f"Optional relative local paths to sync before running (default: ['shared', '{self.owned_dir}']).",
                                },
                                "fetch_paths": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": f"Optional relative remote output files to copy back into local {self.owned_dir}/ or shared/ after completion.",
                                },
                                "timeout_seconds": {
                                    "type": "integer",
                                    "description": "Wall timeout in seconds (5..600, default 180).",
                                },
                            },
                            "required": ["command"],
                        },
                    },
                }
            )
        if self.oracle is not None:
            oracle_props: dict[str, Any] = {
                "witness": {
                    "type": "object",
                    "description": "Candidate witness dict matching the challenge witness_schema.",
                },
                "solver_script": {
                    "type": "string",
                    "description": (
                        "Optional relative path to a workspace Python script or executable binary for multi-seed "
                        "algorithmic warmup stages. Executed as `<script> --seed <int>` (with TIANWEN_ORACLE_SEED env) "
                        "and must print one JSON witness object on stdout."
                    ),
                },
            }
            if is_curriculum_enabled(self.challenge):
                stage_ids = [str(s["id"]) for s in get_curriculum_stages(self.challenge)]
                oracle_props["stage_id"] = {
                    "type": "string",
                    "enum": stage_ids,
                    "description": "Optional curriculum stage ID (defaults to active stage; pass final stage ID to certify the final target directly).",
                }
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "verify_oracle",
                        "description": (
                            "Verify a candidate witness (or a multi-seed algorithmic `solver_script` when required by "
                            "a curriculum warmup stage) deterministically against the pinned challenge oracle."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": oracle_props,
                        },
                    },
                }
            )
        if self.enable_web_search:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "web_search",
                        "description": (
                            "Search public web & peer-reviewed cryptology/CS literature (full web via Zhipu web_search_prime "
                            "+ IACR ePrint with auto query relaxation + OpenAlex + arXiv + Wikipedia). Keep queries concise "
                            "(3-6 keywords, <=70 chars) for best recall! Also accepts IACR ePrint paper_id (e.g. '2022/731')."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "query": {
                                    "type": "string",
                                    "description": "Concise 3-6 keyword search query.",
                                },
                                "source": {
                                    "type": "string",
                                    "enum": ["auto", "web", "eprint", "openalex", "arxiv", "wikipedia", "all"],
                                    "description": "Source selector: 'auto' combines web_prime + IACR ePrint + OpenAlex (default).",
                                },
                                "domain": {
                                    "type": "string",
                                    "description": "Optional domain filter for web search (e.g. 'eprint.iacr.org').",
                                },
                                "paper_id": {
                                    "type": "string",
                                    "description": "Optional real IACR ePrint ID (YYYY/NNNN, e.g. '2022/731') to read its full abstract directly.",
                                },
                                "max_results": {
                                    "type": "integer",
                                    "description": "Max items per source (default 5, max 8).",
                                },
                            },
                        },
                    },
                }
            )
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "web_fetch",
                        "description": (
                            "Fetch and extract clean markdown/text from a public HTTP(S) URL found via web_search "
                            "(e.g. an IACR ePrint abstract/PDF page, arXiv page, or paper URL). Bounded to <=14,000 chars "
                            "with SSRF & zero-spoiler protection. Supports instant cached `offset` paging and `grep` filtering "
                            "to inspect middle tables/sections of long papers without re-downloading."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "url": {
                                    "type": "string",
                                    "description": "Public http:// or https:// URL to fetch and read.",
                                },
                                "max_chars": {
                                    "type": "integer",
                                    "description": "Max characters to return (default 8000, max 14000).",
                                },
                                "offset": {
                                    "type": "integer",
                                    "description": "Optional character offset into a long document (default 0) to read later chunks from cache.",
                                },
                                "grep": {
                                    "type": "string",
                                    "description": "Optional case-insensitive keyword or regex (e.g. 'Table 1|complexity') to extract matching passages with context.",
                                },
                                "no_cache": {
                                    "type": "boolean",
                                    "description": "Bypass cache for fresh fetch (default false).",
                                },
                            },
                            "required": ["url"],
                        },
                    },
                }
            )

        if self.is_lead:
            model_aliases = [str(m["alias"]) for m in self.available_models if m.get("alias")]
            model_note = f" Available models: {', '.join(model_aliases)}." if model_aliases else ""
            tools.extend(
                [
                    {
                        "type": "function",
                        "function": {
                            "name": "spawn_agent",
                            "description": (
                                "Dynamically spawn a new specialist subagent (or a sharded group <name>-1..<name>-k when `tasks` is set) "
                                "with its own workspace directory `workers/<name>/`, custom assignment brief, optional model pin, and physical isolation mode."
                                + model_note
                            ),
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "name": {
                                        "type": "string",
                                        "description": "Lowercase identifier (`a-z0-9_-`, 2-24 chars, e.g. 'alg-explorer', 'verifier', 'simd-solver').",
                                    },
                                    "role_title": {
                                        "type": "string",
                                        "description": "Short 2-7 word role title describing what this subagent owns.",
                                    },
                                    "brief": {
                                        "type": "string",
                                        "description": (
                                            "Self-contained assignment: what hypothesis/code to build, what files to inspect, and what done looks like. "
                                            "IMPORTANT: When `isolation='clean_room'`, state ONLY the target problem & complexity bar—NEVER prescribe a prior ansatz or active-track framing!"
                                        ),
                                    },
                                    "isolation": {
                                        "type": "string",
                                        "enum": ["standard", "zero_import", "clean_room"],
                                        "description": "'standard' (default collaborative worker), 'zero_import' (standalone double-blind verifier isolated from shared/), or 'clean_room' (fresh-slate explorer hidden from peer board chatter).",
                                    },
                                    "model": {
                                        "type": "string",
                                        "description": "Optional model alias from list_agents / available model pool (defaults to campaign default).",
                                    },
                                    "fork": {
                                        "type": "string",
                                        "description": "Optional existing agent name whose conversation history this new worker branches from.",
                                    },
                                    "tasks": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "description": "Optional per-worker task slices to spawn <name>-1..<name>-k in parallel (max 6 slices).",
                                    },
                                    "max_turns_per_wake": {
                                        "type": "integer",
                                        "description": "Max tool-backed turns per sprint for this subagent (8..60, default 36).",
                                    },
                                },
                                "required": ["name", "role_title", "brief"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "send_to_agent",
                            "description": (
                                "Send a follow-up assignment, cross-pollination bridge, or next-stage task to an existing active subagent, "
                                "reusing its warm conversation context and `workers/<name>/` codebase."
                            ),
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "Target active subagent name."},
                                    "message": {"type": "string", "description": "Actionable follow-up instructions or synthesis prompt."},
                                    "reset_context": {
                                        "type": "boolean",
                                        "description": "Set true only to clear bloated chat history back to system prompt while keeping `workers/<name>/` files intact (default false).",
                                    },
                                },
                                "required": ["name", "message"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "kill_agent",
                            "description": (
                                "Permanently retire one or more IDLE (`state='waiting'`) subagents (`state='killed'`) whose hypothesis was falsified or whose task is complete. "
                                "Refuses by default if a target subagent is actively `working` (e.g. streaming a deep reasoning turn or running a solver) unless `force=true`."
                            ),
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "Subagent name to retire (or pass `names` for multiple)."},
                                    "names": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "description": "Optional list of subagent names to retire in one call.",
                                    },
                                    "reason": {"type": "string", "description": "Brief reason (e.g. 'route proven >= 2^80' or 'scouting complete')."},
                                    "force": {
                                        "type": "boolean",
                                        "description": "Set true ONLY to abort an in-flight `working` subagent whose entire mathematical track was already proven dead (default false).",
                                    },
                                },
                                "required": ["reason"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "switch_model",
                            "description": "Switch a waiting subagent (or 'lead') to another model in the pool while preserving its conversation history.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "Agent name (or 'lead')."},
                                    "model": {"type": "string", "description": "Target model alias from available models."},
                                    "reason": {"type": "string", "description": "Why switching models."},
                                },
                                "required": ["name", "model"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "list_agents",
                            "description": "Inspect all active and retired subagents, their states, models, turn counts, owned directories, available models, and campaign budgets.",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "wait_for_agents",
                            "description": "Suspend `@lead` at 0 token cost while spawned/messaged subagents execute their multi-turn sprints in parallel; you will wake automatically when the wave settles or hits a breakthrough.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "summary": {"type": "string", "description": "1-2 sentence summary of active subagent assignments you are waiting on."},
                                },
                                "required": ["summary"],
                            },
                        },
                    },
                ]
            )
        return tools

    def wrapup_tool_definitions(self) -> list[dict[str, Any]]:
        """Restricted toolset for the final wrap-up grace turn (no new shell/search runs)."""
        allowed = (
            {"write_file", "post_board", "park_and_wait", "wait_for_agents", "spawn_agent", "send_to_agent", "kill_agent"}
            if self.is_lead
            else {"write_file", "post_board", "park_and_wait"}
        )
        return [
            t for t in self.tool_definitions()
            if (t.get("function") or {}).get("name") in allowed
        ]

    # ---------- Sandbox Helpers ----------

    def _resolve_workspace_path(self, rel_path: str) -> Path:
        raw = str(rel_path or ".").strip()
        if raw.startswith("/"):
            candidate = Path(raw).resolve()
        else:
            candidate = (self.workspace_dir / raw).resolve()
        try:
            candidate.relative_to(self.workspace_dir)
        except ValueError:
            raise PermissionError(f"Path '{rel_path}' escapes the campaign workspace sandbox")
        return candidate

    def _check_write_allowed(self, target: Path) -> None:
        rel = target.relative_to(self.workspace_dir).as_posix()
        if rel == self.owned_dir or rel.startswith(self.owned_dir + "/"):
            return
        if self.is_lead:
            if rel == "memory" or rel.startswith("memory/"):
                return
            if rel.startswith("shared/"):
                if rel == "shared/CHALLENGE.md":
                    raise PermissionError("shared/CHALLENGE.md is read-only")
                return
            if rel == "results/FINAL_VERIFIED_REPORT.md":
                camp = self.store.get_campaign(self.campaign_id)
                if not camp or int(camp.get("oracle_passed") or 0) <= 0:
                    raise PermissionError(
                        "results/FINAL_VERIFIED_REPORT.md is locked until verify_oracle certifies a final-target witness (oracle_passed > 0)"
                    )
                return
            raise PermissionError(
                f"Lead orchestrator '{self.agent_name}' may write inside '{self.owned_dir}/', 'memory/', 'shared/', "
                f"or 'results/FINAL_VERIFIED_REPORT.md' (delegate 'workers/<subagent>/' edits to that subagent), got '{rel}'"
            )
        if self.is_zero_import:
            if rel == "results/FINAL_VERIFIED_REPORT.md":
                camp = self.store.get_campaign(self.campaign_id)
                if not camp or int(camp.get("oracle_passed") or 0) <= 0:
                    raise PermissionError(
                        "results/FINAL_VERIFIED_REPORT.md is locked until verify_oracle certifies a final-target witness (oracle_passed > 0)"
                    )
                return
            raise PermissionError(
                f"Zero-import verifier '{self.agent_name}' may only write inside '{self.owned_dir}/' "
                f"(never 'shared/', to preserve zero-import double-blind independence), got '{rel}'"
            )
        if self.is_clean_room:
            raise PermissionError(
                f"Clean-room explorer '{self.agent_name}' may only write inside '{self.owned_dir}/' "
                f"(never 'shared/', to preserve strict clean-room isolation; share findings via post_board), got '{rel}'"
            )
        if rel.startswith("shared/"):
            if rel == "shared/CHALLENGE.md":
                raise PermissionError("shared/CHALLENGE.md is read-only")
            if rel == "shared/plan.json":
                raise PermissionError("shared/plan.json is maintained exclusively by @lead")
            return
        raise PermissionError(
            f"Subagent '{self.agent_name}' may only write inside '{self.owned_dir}/' or 'shared/', got '{rel}'"
        )

    def _sanitized_env(self) -> dict[str, str]:
        env = {}
        for k, v in os.environ.items():
            ku = k.upper()
            if any(tok in ku for tok in ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "AUTH")):
                continue
            env[k] = v
        path_parts = []
        if self.worker_python and Path(self.worker_python).exists():
            wpy = Path(self.worker_python)
            py_bin = str(wpy.parent)
            path_parts.append(py_bin)
            env["TIANWEN_PYTHON"] = str(wpy)
            env["VIRTUAL_ENV"] = str(wpy.parent.parent)
        path_parts.append(env.get("PATH", "/usr/bin:/bin"))
        env["PATH"] = ":".join(path_parts)
        # Zero-shared-import / clean-room isolation: PYTHONPATH points strictly to the agent's own directory
        if self.is_zero_import or self.is_clean_room:
            env["PYTHONPATH"] = str(self.workspace_dir / self.owned_dir)
        else:
            env["PYTHONPATH"] = str(self.workspace_dir)
        return env

    def _live_agents_map(self) -> dict[str, dict[str, Any]]:
        rows = self.store.list_agents(self.campaign_id)
        return {str(r["name"]).lower(): r for r in rows}

    # ---------- Dispatch ----------

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        wake_num: int | None = None,
        turn_num: int | None = None,
        wrapup_only: bool | None = None,
    ) -> str:
        eff_wake = int(self.current_wake_num if wake_num is None else wake_num)
        eff_turn = int(self.current_turn_num if turn_num is None else turn_num)
        eff_wrapup = bool(self.wrapup_only if wrapup_only is None else wrapup_only)
        t0 = time.monotonic()
        args_clean = arguments if isinstance(arguments, dict) else {}
        args_prev = json.dumps(args_clean, ensure_ascii=False)[:280]
        allowed, used, limit = self.store.try_charge_tool_call(self.campaign_id, self.agent_name)
        if not allowed:
            err_msg = f"Tool call budget exhausted ({used}/{limit})"
            out = json.dumps({"ok": False, "error": err_msg})
            self.store.record_tool_call(
                self.campaign_id,
                agent_name=self.agent_name,
                tool_name=name,
                ok=False,
                elapsed_sec=round(time.monotonic() - t0, 4),
                wake_num=eff_wake,
                turn_num=eff_turn,
                args_preview=args_prev,
                result_bytes=len(out.encode("utf-8")),
                error=err_msg,
            )
            return out
        if eff_wrapup:
            allowed_wrap = (
                {"write_file", "post_board", "park_and_wait", "wait_for_agents", "spawn_agent", "send_to_agent", "kill_agent"}
                if self.is_lead
                else {"write_file", "post_board", "park_and_wait"}
            )
            if name not in allowed_wrap:
                err_msg = f"Tool '{name}' is disabled during the final wrap-up grace turn (only {sorted(allowed_wrap)} allowed)."
                out = json.dumps({"ok": False, "error": err_msg})
                self.store.record_tool_call(
                    self.campaign_id,
                    agent_name=self.agent_name,
                    tool_name=name,
                    ok=False,
                    elapsed_sec=round(time.monotonic() - t0, 4),
                    wake_num=eff_wake,
                    turn_num=eff_turn,
                    args_preview=args_prev,
                    result_bytes=len(out.encode("utf-8")),
                    error=err_msg,
                )
                return out
            if name == "write_file":
                req_path = str(args_clean.get("path") or "").strip().strip("/")
                ok_wrap_path = (
                    (self.is_lead and (req_path == "shared/plan.json" or (req_path.startswith("memory/") and req_path.endswith(".md"))))
                    or req_path == f"{self.owned_dir}/CHECKPOINT_NOTES.md"
                )
                if not ok_wrap_path:
                    err_msg = (
                        f"During wrap-up grace turn, write_file is restricted to `{self.owned_dir}/CHECKPOINT_NOTES.md`"
                        + (" (or `memory/*.md` / `shared/plan.json`)" if self.is_lead else "")
                        + f", got '{req_path}'."
                    )
                    out = json.dumps({"ok": False, "error": err_msg})
                    self.store.record_tool_call(
                        self.campaign_id,
                        agent_name=self.agent_name,
                        tool_name=name,
                        ok=False,
                        elapsed_sec=round(time.monotonic() - t0, 4),
                        wake_num=eff_wake,
                        turn_num=eff_turn,
                        args_preview=args_prev,
                        result_bytes=len(out.encode("utf-8")),
                        error=err_msg,
                    )
                    return out

        self.store.update_agent(self.campaign_id, self.agent_name, current_activity=f"tool:{name}")
        ok_flag = False
        err_text = ""
        try:
            handler = getattr(self, f"_tool_{name}", None)
            if handler is None:
                err_text = f"Unknown tool: {name}"
                out = json.dumps({"ok": False, "error": err_text})
            else:
                result = handler(args_clean)
                ok_flag = bool(result.get("ok", True)) if isinstance(result, dict) else True
                if not ok_flag and isinstance(result, dict):
                    err_text = str(result.get("error") or "")[:500]
                out = json.dumps(result, ensure_ascii=False)
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {exc}"
            out = json.dumps({"ok": False, "error": err_text}, ensure_ascii=False)
        self.store.record_tool_call(
            self.campaign_id,
            agent_name=self.agent_name,
            tool_name=name,
            ok=ok_flag,
            elapsed_sec=round(time.monotonic() - t0, 4),
            wake_num=eff_wake,
            turn_num=eff_turn,
            args_preview=args_prev,
            result_bytes=len(out.encode("utf-8")),
            error=err_text,
        )
        return out

    def _check_clean_room_command(self, cmd: str, cwd_rel: str) -> str | None:
        """Prevent `clean_room` shell/remote commands from reading `shared/*` notes or peer `workers/*`."""
        if not self.is_clean_room:
            return None
        norm_cwd = str(cwd_rel or ".").strip().strip("/")
        own = str(self.owned_dir or "").strip().strip("/")
        if norm_cwd not in ("", ".") and not (norm_cwd == own or norm_cwd.startswith(own + "/")):
            return (
                f"Blocked in Cold Fresh-Slate clean-room mode: working directory '{cwd_rel}' is outside '{self.owned_dir}/'."
            )
        if re.search(r"(?:^|[\s'\"=(/])shared/(?!CHALLENGE\.md(?:\b|$))", cmd):
            return (
                "Blocked in Cold Fresh-Slate clean-room mode: only `shared/CHALLENGE.md` is accessible inside `shared/` "
                f"(prior-wave notes under `shared/` are hidden to prevent groupthink; work inside `{self.owned_dir}/`)."
            )
        own_leaf = Path(own).name if own.startswith("workers/") else ""
        if own_leaf:
            for m in re.finditer(r"(?:^|[\s'\"=(/])workers/([A-Za-z0-9_-]+)", cmd):
                if m.group(1) != own_leaf:
                    return (
                        f"Blocked in Cold Fresh-Slate clean-room mode: peer directory 'workers/{m.group(1)}' is hidden."
                    )
        if re.search(r"memory/(?:ACTIVE_LEDGER|CAMPAIGN_SUMMARY|ARCHIVE_LOG)\.md", cmd):
            return "Blocked in Cold Fresh-Slate clean-room mode: active-track memory files are hidden."
        return None

    def _tool_list_files(self, args: dict[str, Any]) -> dict[str, Any]:
        root = self._resolve_workspace_path(args.get("path", "."))
        root_rel = root.relative_to(self.workspace_dir).as_posix()
        if self.is_clean_room and root_rel not in (".", "shared", "memory") and not (
            root_rel == self.owned_dir or root_rel.startswith(self.owned_dir + "/")
        ):
            return {
                "ok": False,
                "error": (
                    f"Blocked in Cold Fresh-Slate clean-room mode: directory '{root_rel}' is hidden. "
                    f"Allowed paths: `{self.owned_dir}/`, `shared/CHALLENGE.md`, `memory/PRIMITIVES.md`, `memory/GRAVEYARD.md`, `memory/ASSUMPTIONS.md`."
                ),
            }
        max_depth = max(1, min(6, int(args.get("max_depth", 3))))
        if not root.exists():
            return {"ok": False, "error": f"Directory not found: {args.get('path', '.')}"}
        entries: list[str] = []
        base_parts = len(root.parts)
        for p in sorted(root.rglob("*")):
            if len(p.parts) - base_parts > max_depth:
                continue
            if any(part.startswith(".") or part == "__pycache__" for part in p.parts[base_parts:]):
                continue
            rel = p.relative_to(self.workspace_dir).as_posix()
            if self.is_clean_room:
                if p.is_dir():
                    if rel not in ("shared", "memory", "workers") and not (
                        rel == self.owned_dir or rel.startswith(self.owned_dir + "/")
                    ):
                        continue
                elif not is_clean_room_allowed_relpath(rel, self.owned_dir):
                    continue
            if p.is_dir():
                entries.append(rel + "/")
            else:
                entries.append(f"{rel} ({p.stat().st_size}B)")
            if len(entries) >= 300:
                entries.append("... [truncated at 300 entries]")
                break
        return {"ok": True, "entries": entries}

    def _tool_read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_workspace_path(args["path"])
        rel = target.relative_to(self.workspace_dir).as_posix()
        if self.is_clean_room and not is_clean_room_allowed_relpath(rel, self.owned_dir):
            return {
                "ok": False,
                "error": (
                    f"Blocked in Cold Fresh-Slate clean-room mode: '{rel}' contains prior/active-track artifacts and is hidden to prevent anchoring. "
                    f"Allowed files: `shared/CHALLENGE.md`, `{self.owned_dir}/`, `memory/PRIMITIVES.md`, `memory/GRAVEYARD.md`, and `memory/ASSUMPTIONS.md`."
                ),
            }
        if not target.is_file():
            return {"ok": False, "error": f"File not found: {args['path']}"}
        raw_text = target.read_text(encoding="utf-8", errors="replace")
        lines = raw_text.splitlines()
        total = len(lines)
        start = max(1, int(args.get("start_line", 1)))
        end = min(total, int(args.get("end_line", start + 299)))
        snippet = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
        out: dict[str, Any] = {
            "ok": True,
            "path": rel,
            "total_lines": total,
            "start_line": start,
            "end_line": end,
            "content": _truncate_head_tail(snippet, 16000),
        }
        bmeta = memory_file_budget_meta(rel, raw_text)
        if bmeta is not None:
            out.update(bmeta)
        return out

    def _tool_grep_files(self, args: dict[str, Any]) -> dict[str, Any]:
        pattern = str(args.get("pattern") or "")
        rx = re.compile(pattern)
        root = self._resolve_workspace_path(args.get("path", "."))
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
        matches: list[str] = []
        for f in files:
            if f.stat().st_size > 2_000_000 or f.suffix in (".o", ".out", ".bin", ".sqlite3", ".db", ".png", ".pdf"):
                continue
            if "__pycache__" in f.parts:
                continue
            rel = f.relative_to(self.workspace_dir).as_posix()
            if self.is_clean_room and not is_clean_room_allowed_relpath(rel, self.owned_dir):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for idx, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    matches.append(f"{rel}:{idx}: {line[:240]}")
                    if len(matches) >= 120:
                        return {"ok": True, "matches": matches, "truncated": True}
        return {"ok": True, "matches": matches, "truncated": False}

    def _tool_write_file(self, args: dict[str, Any]) -> dict[str, Any]:
        if "path" not in args or not str(args.get("path") or "").strip():
            return {"ok": False, "error": "Missing required argument 'path' for write_file (expected keys: path, content)."}
        target = self._resolve_workspace_path(args["path"])
        self._check_write_allowed(target)
        rel = target.relative_to(self.workspace_dir).as_posix()
        content = str(args.get("content") or "")
        budget_err = check_memory_write_budget(rel, content)
        if budget_err:
            return {"ok": False, "error": budget_err}
        if rel == "shared/plan.json":
            plan_err = _validate_plan_json(content)
            if plan_err:
                return {"ok": False, "error": plan_err}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        out: dict[str, Any] = {
            "ok": True,
            "path": rel,
            "bytes_written": len(content.encode("utf-8")),
        }
        bmeta = memory_file_budget_meta(rel, content)
        if bmeta is not None:
            out.update(bmeta)
        return out

    def _tool_edit_file(self, args: dict[str, Any]) -> dict[str, Any]:
        missing = [k for k in ("path", "target", "replacement") if k not in args]
        if missing:
            return {
                "ok": False,
                "error": (
                    f"Missing required argument(s) for edit_file: {', '.join(missing)} "
                    f"(expected keys: path, target, replacement)."
                ),
            }
        target = self._resolve_workspace_path(args["path"])
        self._check_write_allowed(target)
        if not target.is_file():
            return {"ok": False, "error": f"File not found: {args['path']}"}
        old = target.read_text(encoding="utf-8")
        needle = str(args["target"])
        if needle not in old:
            return {"ok": False, "error": "Target substring not found in file"}
        count = old.count(needle)
        new = old.replace(needle, str(args["replacement"]))
        rel = target.relative_to(self.workspace_dir).as_posix()
        budget_err = check_memory_write_budget(rel, new)
        if budget_err:
            return {"ok": False, "error": budget_err}
        if rel == "shared/plan.json":
            plan_err = _validate_plan_json(new)
            if plan_err:
                return {"ok": False, "error": plan_err}
        target.write_text(new, encoding="utf-8")
        out: dict[str, Any] = {
            "ok": True,
            "path": rel,
            "replacements": count,
        }
        bmeta = memory_file_budget_meta(rel, new)
        if bmeta is not None:
            out.update(bmeta)
        return out

    def _tool_load_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        name = str(args.get("name") or "").strip().lower()
        ok, text = load_skill_text(name, role=self.role, extra_skills_dir=self.extra_skills_dir)
        if not ok:
            return {"ok": False, "error": text}
        return {"ok": True, "name": name, "content": text}

    def _tool_run_shell(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.enable_shell:
            return {
                "ok": False,
                "error": (
                    "Local command execution (run_shell) is disabled by default for safety. "
                    "Set `team.enable_shell: true` in your challenge config or pass `--allow-shell` on trusted machines."
                ),
            }
        cmd = str(args.get("command") or "").strip()
        if not cmd:
            return {"ok": False, "error": "Empty command"}
        if _FORBIDDEN_RE.search(cmd):
            return {
                "ok": False,
                "error": "Blocked by zero-spoiler & credential sandbox guardrail (forbidden path or secret reference).",
            }
        # Block escaping workspace via absolute paths outside the campaign directory
        for abs_m in re.findall(r"(?:/Users/|/home/|/root/|/Volumes/|/etc/|/private/|/opt/|/var/|/mnt/)[^\s'\"`;|&]+", cmd):
            try:
                p = Path(abs_m).resolve()
                p.relative_to(self.workspace_dir)
            except Exception:
                # Allow our configured worker_python path only
                if self.worker_python and abs_m.startswith(str(Path(self.worker_python).parent)):
                    continue
                return {
                    "ok": False,
                    "error": f"Blocked by workspace sandbox: external path '{abs_m}' is outside campaign workspace.",
                }
        # Process & CPU hygiene guardrail for detached background jobs (& / nohup)
        if is_detached_bg_command(cmd):
            shell_only = _strip_heredocs_and_quotes(cmd)
            if not re.search(r"\b(?:g?timeout)\b", shell_only):
                return {
                    "ok": False,
                    "error": (
                        "Blocked by process hygiene guardrail: detached background jobs (& / nohup) MUST be "
                        "wrapped with `timeout <secs>` (e.g. `timeout 600 python3 ... &`) so jobs never leak unbounded zombies."
                    ),
                }
            if self.max_concurrent_solvers > 0:
                active_heavy = _count_active_heavy_solver_procs(self.workspace_dir)
                if active_heavy >= self.max_concurrent_solvers:
                    return {
                        "ok": False,
                        "error": (
                            f"Blocked by CPU oversubscription guard: {active_heavy} heavy solver processes are already "
                            f"active (team cap = {self.max_concurrent_solvers}). Reap superseded background jobs or wait "
                            f"before launching another background batch (foreground quick probes remain allowed)."
                        ),
                    }
        cwd = self._resolve_workspace_path(args.get("cwd", "."))
        if not cwd.is_dir():
            return {"ok": False, "error": f"Working directory not found: {args.get('cwd', '.')}"}
        cr_err = self._check_clean_room_command(cmd, cwd.relative_to(self.workspace_dir).as_posix())
        if cr_err:
            return {"ok": False, "error": cr_err}
        timeout = max(1, min(300, int(args.get("timeout_seconds", 120))))
        return run_local_with_rss_guard(
            cmd,
            cwd=cwd,
            env=self._sanitized_env(),
            timeout_seconds=timeout,
            max_rss_gb=self.max_local_rss_gb,
            has_remote_nodes=(self.remote_executor is not None),
        )

    def _tool_run_remote(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.remote_executor is None:
            return {"ok": False, "error": "No remote compute nodes configured for this campaign."}
        node_name = str(args.get("node") or self.remote_executor.node_names()[0])
        cmd_str = str(args.get("command") or "")
        cwd_str = str(args.get("cwd") or ".")
        cr_err = self._check_clean_room_command(cmd_str, cwd_str)
        if cr_err:
            return {"ok": False, "error": cr_err}
        sync_raw = args.get("sync_paths")
        sync_paths = [str(p) for p in sync_raw] if isinstance(sync_raw, list) else None
        if self.is_clean_room and sync_paths is not None:
            for sp in sync_paths:
                if not is_clean_room_allowed_relpath(sp, self.owned_dir):
                    return {
                        "ok": False,
                        "error": (
                            f"Blocked in Cold Fresh-Slate clean-room mode: sync_paths entry '{sp}' is outside `{self.owned_dir}/`."
                        ),
                    }
        fetch_raw = args.get("fetch_paths")
        fetch_paths = [str(p) for p in fetch_raw] if isinstance(fetch_raw, list) else None
        default_sync = [self.owned_dir] if (self.is_zero_import or self.is_clean_room) else ["shared", self.owned_dir]
        return self.remote_executor.run(
            node_name=node_name,
            command=cmd_str,
            cwd=cwd_str,
            sync_paths=sync_paths,
            fetch_paths=fetch_paths,
            timeout_seconds=int(args.get("timeout_seconds", 180)),
            default_sync_paths=default_sync,
            allowed_write_check=self._check_write_allowed,
        )

    def _tool_read_board(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.is_clean_room:
            return {
                "ok": False,
                "error": (
                    "Blocked in Cold Fresh-Slate clean-room mode: active-track board chatter is intentionally hidden "
                    "so you are uncontaminated by sunk-cost momentum. Rely on shared/CHALLENGE.md, memory/PRIMITIVES.md, "
                    "memory/GRAVEYARD.md, and memory/ASSUMPTIONS.md, then publish your verified proposal via post_board."
                ),
            }
        since = int(args.get("since_seq", 0))
        limit = max(1, min(60, int(args.get("limit", 30))))
        msgs = self.store.get_board_messages(self.campaign_id, since_seq=since, limit=limit)
        if msgs:
            max_seq = max(m["seq"] for m in msgs)
            cur = self.store.get_agent(self.campaign_id, self.agent_name)
            if cur and max_seq > int(cur["last_board_seq_read"]):
                self.store.update_agent(self.campaign_id, self.agent_name, last_board_seq_read=max_seq)
        return {"ok": True, "messages": msgs, "latest_seq": self.store.latest_board_seq(self.campaign_id)}

    def _tool_post_board(self, args: dict[str, Any]) -> dict[str, Any]:
        body = str(args.get("body") or "").strip()
        if not body:
            return {"ok": False, "error": "Board message body cannot be empty"}
        kind = str(args.get("kind") or "update")
        explicit = [str(m).lstrip("@").strip().lower() for m in (args.get("mentions") or [])]
        inline = [m.lower() for m in _MENTION_RE.findall(body)]
        raw_mentions = set(explicit + inline)
        live_map = self._live_agents_map()
        resolved: list[str] = []
        if "all" in raw_mentions:
            resolved = [
                n for n, info in sorted(live_map.items())
                if n != self.agent_name
                and info.get("state") != "killed"
                and str(info.get("isolation_mode") or "standard") != "clean_room"
            ]
        else:
            for m in sorted(raw_mentions):
                if m in live_map and m != self.agent_name:
                    resolved.append(m)

        msg = self.store.post_board_message(
            self.campaign_id,
            author=self.agent_name,
            body=body,
            mentions=resolved,
            kind=kind,
        )
        self.posted_this_wake = True
        self.store.update_agent(self.campaign_id, self.agent_name, last_board_seq_read=msg["seq"])

        wake_notes: list[str] = []
        if kind == "final":
            wake_targets: list[str] = []
            if resolved:
                wake_notes.append("kind='final' posts do not wake peers (prevents mutual-ack consolidation loops)")
        else:
            wake_targets = []
            for target in resolved:
                tinfo = live_map.get(target) or {}
                t_iso = str(tinfo.get("isolation_mode") or "standard")
                if tinfo.get("state") == "killed":
                    wake_notes.append(f"@{target} is retired/killed (skipped wake)")
                    continue
                if t_iso == "clean_room":
                    wake_notes.append(
                        f"@{target} runs in clean-room isolation (skipped peer @mention to preserve uncontaminated slate)"
                    )
                    continue
                if t_iso == "zero_import" and kind == "audit" and not self.is_lead:
                    wake_notes.append(
                        f"kind='audit' peer confirmations do not auto-wake verifier @{target} (prevents audit ping-pong; "
                        "use kind='breakthrough', 'update', 'question', or 'redteam' when requesting fresh verification)"
                    )
                    continue
                wake_targets.append(target)

            if kind == "breakthrough" and "lead" in live_map and self.agent_name != "lead" and "lead" not in wake_targets:
                wake_targets.append("lead")

        if kind == "breakthrough" or (self.is_clean_room and kind == "redteam"):
            pri = 3
        elif kind == "redteam" or self.is_lead:
            pri = 4
        else:
            pri = 10
        for target in wake_targets:
            t_pri = 2 if (target == "lead" and kind == "breakthrough") else (4 if target == "lead" else pri)
            self.store.enqueue_wake(
                self.campaign_id,
                target,
                reason=f"Mentioned by @{self.agent_name} in #{msg['seq']} ({kind})",
                triggered_by_seq=msg["seq"],
                priority=t_pri,
            )
        out: dict[str, Any] = {"ok": True, "seq": msg["seq"], "mentions": resolved, "woken_peers": wake_targets}
        if wake_notes:
            out["wake_notes"] = wake_notes
        return out

    @staticmethod
    def _extract_json_witness(stdout: str) -> dict[str, Any] | None:
        text = (stdout or "").strip()
        if not text:
            return None
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    pass
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def _evaluate_seeded_solver(
        self,
        *,
        solver_script: str,
        gate: dict[str, Any],
        params_override: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Execute a workspace solver across fresh random seeds and verify every witness against PinnedOracle."""
        target = self._resolve_workspace_path(solver_script)
        if not target.is_file():
            return {"solver_script": solver_script}, {
                "passed": False,
                "mismatches": ["solver_script_not_found"],
                "error": f"solver_script not found: {solver_script}",
            }
        rel_script = target.relative_to(self.workspace_dir).as_posix()
        num_seeds = int(gate["num_seeds"])
        per_seed_timeout = int(gate["timeout_seconds"])
        distinct_fields = list(gate.get("distinct_fields") or [])
        xor_pair = list(gate.get("require_distinct_xor_pair") or [])

        seeds: list[int] = []
        while len(seeds) < num_seeds:
            s = secrets.randbelow(2**31 - 1) + 1
            if s not in seeds:
                seeds.append(s)

        py_exe = self.worker_python if (self.worker_python and Path(self.worker_python).is_file()) else sys.executable
        base_env = self._sanitized_env()
        runs: list[dict[str, Any]] = []
        witnesses: list[dict[str, Any]] = []
        mismatches: list[str] = []

        for seed in seeds:
            env = dict(base_env)
            env["TIANWEN_ORACLE_SEED"] = str(seed)
            if target.suffix == ".py":
                cmd = f"{shlex.quote(py_exe)} {shlex.quote(str(target))} --seed {seed}"
            else:
                if not os.access(target, os.X_OK):
                    mismatches.append("solver_script_not_executable")
                    runs.append({"seed": seed, "passed": False, "error": f"{rel_script} is not executable"})
                    break
                cmd = f"{shlex.quote(str(target))} --seed {seed}"
            run_res = run_local_with_rss_guard(
                cmd,
                cwd=self.workspace_dir,
                env=env,
                timeout_seconds=per_seed_timeout,
                max_rss_gb=self.max_local_rss_gb,
                has_remote_nodes=(self.remote_executor is not None),
            )
            if not run_res.get("ok"):
                mismatches.append(f"seed_{seed}_exec_failed")
                runs.append(
                    {
                        "seed": seed,
                        "passed": False,
                        "exit_code": run_res.get("exit_code"),
                        "timed_out": run_res.get("timed_out"),
                        "elapsed_sec": run_res.get("elapsed_sec"),
                        "stderr": str(run_res.get("stderr") or "")[:300],
                        "error": str(run_res.get("error") or ""),
                    }
                )
                continue
            cand = self._extract_json_witness(str(run_res.get("stdout") or ""))
            if cand is None:
                mismatches.append(f"seed_{seed}_invalid_json_witness")
                runs.append(
                    {
                        "seed": seed,
                        "passed": False,
                        "elapsed_sec": run_res.get("elapsed_sec"),
                        "stdout": str(run_res.get("stdout") or "")[:240],
                    }
                )
                continue
            ev = self.oracle.evaluate(cand, parameters_override=params_override)
            ok_ev = bool(ev.get("passed"))
            if not ok_ev:
                mismatches.append(f"seed_{seed}_oracle_failed:{','.join(ev.get('mismatches') or [])}")
            witnesses.append(cand)
            runs.append(
                {
                    "seed": seed,
                    "passed": ok_ev,
                    "elapsed_sec": run_res.get("elapsed_sec"),
                    "oracle_mismatches": ev.get("mismatches") or [],
                    "verified_summary": ev.get("verified_summary") or {},
                }
            )

        if len(witnesses) == num_seeds and not mismatches:
            # Pairwise distinctness checks block hardcoded single-witness tables / constant scripts
            for fld in distinct_fields:
                vals = [str(w.get(fld) or "").strip().lower() for w in witnesses]
                if len(set(vals)) < num_seeds:
                    mismatches.append(f"duplicate_{fld}_across_seeds")
            if len(xor_pair) == 2:
                f1, f2 = xor_pair[0], xor_pair[1]
                deltas: set[int] = set()
                for w in witnesses:
                    try:
                        d = int(str(w.get(f1) or ""), 16) ^ int(str(w.get(f2) or ""), 16)
                        deltas.add(d)
                    except ValueError:
                        mismatches.append("invalid_hex_in_xor_pair")
                if len(deltas) < num_seeds and "invalid_hex_in_xor_pair" not in mismatches:
                    mismatches.append(f"duplicate_delta_{f1}_xor_{f2}_across_seeds")

        passed = (len(runs) == num_seeds) and all(r.get("passed") for r in runs) and (not mismatches)
        witness_payload = {
            "solver_script": rel_script,
            "seeds": seeds,
            "witnesses": witnesses,
        }
        result_payload = {
            "passed": passed,
            "mismatches": mismatches,
            "seeded_solver_gate": True,
            "solver_script": rel_script,
            "num_seeds": num_seeds,
            "seeded_runs": runs,
            "verified_summary": {
                "solver_script": rel_script,
                "passed_seeds": sum(1 for r in runs if r.get("passed")),
                "num_seeds": num_seeds,
                "max_elapsed_sec": max((float(r.get("elapsed_sec") or 0.0) for r in runs), default=0.0),
            },
        }
        return witness_payload, result_payload

    def _tool_verify_oracle(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.oracle is None:
            return {"ok": False, "error": "No deterministic oracle configured for this campaign"}

        camp_now = self.store.get_campaign(self.campaign_id)
        challenge = self.challenge or (camp_now.get("challenge") if camp_now else {}) or {}
        cur_enabled = is_curriculum_enabled(challenge)
        current_stage_idx = int((camp_now or {}).get("curriculum_stage_idx") or 0)
        target_stage_idx = current_stage_idx
        target_stage: dict[str, Any] | None = None
        params_override: dict[str, Any] | None = None
        stage_is_final = True

        if cur_enabled:
            req_stage_id = str(args.get("stage_id") or "").strip()
            if req_stage_id:
                found = get_stage_by_id(challenge, req_stage_id)
                if found is None:
                    valid_ids = [s["id"] for s in get_curriculum_stages(challenge)]
                    return {"ok": False, "error": f"Unknown stage_id {req_stage_id!r}. Valid stages: {valid_ids}"}
                target_stage_idx, target_stage = found
            else:
                target_stage = get_active_stage(challenge, current_stage_idx)
            if target_stage is not None:
                params_override = dict(target_stage.get("oracle_parameters") or {})
                stage_is_final = is_final_stage(challenge, target_stage_idx)

        gate = get_seeded_solver_gate(target_stage)
        solver_script = str(args.get("solver_script") or "").strip()
        witness = args.get("witness")

        if gate is not None:
            if not solver_script:
                return {
                    "ok": False,
                    "passed": False,
                    "mismatches": ["seeded_solver_script_required"],
                    "error": (
                        f"Stage `{target_stage['id']}` enforces a multi-seed algorithmic verification gate "
                        f"({gate['num_seeds']} fresh random seeds, <={gate['timeout_seconds']}s/seed, distinct "
                        f"{gate['distinct_fields']}) to prevent static table memorization. Pass "
                        f"`solver_script='<relative/path>'` accepting `--seed <int>` (or env `TIANWEN_ORACLE_SEED`) "
                        f"and printing a JSON witness object on stdout."
                    ),
                }
            witness, res = self._evaluate_seeded_solver(
                solver_script=solver_script,
                gate=gate,
                params_override=params_override,
            )
        else:
            if not isinstance(witness, dict):
                return {"ok": False, "error": "witness must be a JSON object"}
            res = self.oracle.evaluate(witness, parameters_override=params_override)
        if target_stage is not None:
            res["stage_id"] = str(target_stage["id"])
            res["stage_label"] = str(target_stage.get("label") or target_stage["id"])
            res["stage_is_final"] = bool(stage_is_final)

        passed = bool(res.get("passed"))
        receipt_rel = ""
        if passed:
            ts = int(time.time())
            rdir = self.workspace_dir / "results"
            rdir.mkdir(parents=True, exist_ok=True)
            prefix = f"stage_{target_stage['id']}_OK" if (target_stage is not None and not stage_is_final) else "certified_OK"
            rfile = rdir / f"{prefix}_{ts}_{self.agent_name}.json"
            rfile.write_text(
                json.dumps(
                    {
                        "status": "OK!" if stage_is_final else f"STAGE_OK:{target_stage['id']}",
                        "agent": self.agent_name,
                        "timestamp": ts,
                        "stage_id": target_stage["id"] if target_stage else "final",
                        "witness": witness,
                        "oracle_result": res,
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            receipt_rel = rfile.relative_to(self.workspace_dir).as_posix()

        rid = self.store.record_oracle_receipt(
            self.campaign_id,
            agent_name=self.agent_name,
            passed=passed,
            witness=witness,
            result=res,
            receipt_path=receipt_rel,
            count_as_final=stage_is_final,
        )

        live_map = self._live_agents_map()
        active_verifiers = [
            n for n, info in sorted(live_map.items())
            if info.get("state") != "killed" and info.get("isolation_mode") == "zero_import"
        ]
        has_lead = "lead" in live_map

        if passed and stage_is_final:
            summary_json = json.dumps(res.get("verified_summary") or {}, ensure_ascii=False)
            notify_names: list[str] = []
            if has_lead:
                notify_names.append("lead")
            for vn in active_verifiers:
                if vn not in notify_names:
                    notify_names.append(vn)
            mention_hdr = " ".join(f"@{n}" for n in notify_names) if notify_names else f"@{self.agent_name}"
            verifier_tag = f"`@{active_verifiers[0]}`" if active_verifiers else ("`@lead`" if has_lead else f"`@{self.agent_name}`")
            post = self.store.post_board_message(
                self.campaign_id,
                author="oracle",
                mentions=notify_names,
                kind="breakthrough",
                body=(
                    f"{mention_hdr} **[ORACLE CERTIFIED OK! — Receipt #{rid}]**\n"
                    f"Submitted by `@{self.agent_name}` | Receipt saved to `{receipt_rel}`\n"
                    f"- Verified summary: `{summary_json}`\n"
                    f"- Witness: `{json.dumps(witness, ensure_ascii=False)}`\n"
                    f"{verifier_tag}: Please perform the final independent verification and write `results/FINAL_VERIFIED_REPORT.md`."
                ),
            )
            for tgt in notify_names:
                if tgt != self.agent_name:
                    self.store.enqueue_wake(
                        self.campaign_id,
                        tgt,
                        reason=f"ORACLE CERTIFIED OK! (#{post['seq']})",
                        triggered_by_seq=post["seq"],
                        priority=1,
                    )
        elif passed and not stage_is_final and target_stage is not None:
            stages = get_curriculum_stages(challenge)
            next_idx = min(len(stages) - 1, max(current_stage_idx, target_stage_idx + 1))
            next_stage = stages[next_idx]
            advanced = next_idx > current_stage_idx
            if advanced:
                used_calls = int((camp_now or {}).get("used_model_calls") or 0)
                self.store.update_campaign(
                    self.campaign_id,
                    curriculum_stage_idx=next_idx,
                    curriculum_stage_start_calls=used_calls,
                )
            summary_json = json.dumps(res.get("verified_summary") or {}, ensure_ascii=False)
            if has_lead:
                notify_stage = ["lead"] + [v for v in active_verifiers if v != "lead"]
            else:
                notify_stage = [
                    n for n, info in sorted(live_map.items())
                    if info.get("state") != "killed" and str(info.get("isolation_mode") or "standard") != "clean_room"
                ]
            post = self.store.post_board_message(
                self.campaign_id,
                author="oracle",
                mentions=notify_stage,
                kind="breakthrough",
                body=(
                    f"{' '.join('@' + n for n in notify_stage)} **[CURRICULUM STAGE CERTIFIED OK! — `{target_stage['id']}` Receipt #{rid}]**\n"
                    f"Submitted by `@{self.agent_name}` | Receipt saved to `{receipt_rel}` | Verified: `{summary_json}`\n"
                    + (
                        f"- **UNLOCKED NEXT STAGE**: **`{next_stage['id']}` — {next_stage['label']}** (`oracle_parameters={next_stage.get('oracle_parameters')}`)\n"
                        f"- **Immediate Priority**: Distill generalizable mathematical primitives from `{target_stage['id']}` into `memory/PRIMITIVES.md` and transition the team to `{next_stage['id']}`!"
                        if advanced
                        else f"- Note: campaign is already at stage `{next_stage['id']}`."
                    )
                ),
            )
            if advanced:
                if has_lead:
                    if self.agent_name != "lead":
                        self.store.enqueue_wake(
                            self.campaign_id,
                            "lead",
                            reason=f"Curriculum stage {target_stage['id']} certified -> unlocked {next_stage['id']} (#{post['seq']}): distill primitives & reuse/retire/spawn subagents",
                            triggered_by_seq=post["seq"],
                            priority=2,
                        )
                else:
                    for tgt in notify_stage:
                        if tgt != self.agent_name:
                            self.store.enqueue_wake(
                                self.campaign_id,
                                tgt,
                                reason=f"Curriculum unlocked {next_stage['id']} (#{post['seq']})",
                                triggered_by_seq=post["seq"],
                                priority=4,
                            )
        res["advanced_to_stage"] = next_stage["id"] if (passed and not stage_is_final and target_stage is not None and advanced) else ""
        return {"ok": True, "receipt_id": rid, "receipt_path": receipt_rel, **res}

    def _resolve_model_choice(self, requested: str) -> tuple[bool, str, str]:
        req = str(requested or "").strip()
        if not req or req == "default":
            return True, "", ""
        known_aliases = {str(m["alias"]): str(m["alias"]) for m in self.available_models if m.get("alias")}
        known_api = {str(m["api_model"]): str(m["alias"]) for m in self.available_models if m.get("api_model") and m.get("alias")}
        if req in known_aliases:
            return True, known_aliases[req], ""
        if req in known_api:
            return True, known_api[req], ""
        if not self.available_models:
            return True, req, ""
        valid = sorted(set(known_aliases.keys()) | set(known_api.keys()))
        return False, "", f"Unknown model {req!r}. Available models: {valid}"

    def _tool_spawn_agent(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.is_lead:
            return {"ok": False, "error": "Only @lead may call spawn_agent."}
        base_name = str(args.get("name") or "").strip().lower().lstrip("@")
        role_title = str(args.get("role_title") or "Research Specialist").strip()[:120]
        brief = str(args.get("brief") or "").strip()
        isolation = str(args.get("isolation") or "standard").strip().lower()
        if isolation not in ("standard", "zero_import", "clean_room"):
            return {"ok": False, "error": f"Invalid isolation={isolation!r}; choose 'standard', 'zero_import', or 'clean_room'."}
        if not brief:
            return {"ok": False, "error": "brief is required and must describe what the subagent owns and what done looks like."}

        tasks_raw = args.get("tasks")
        task_slices = [str(t).strip() for t in tasks_raw if str(t).strip()] if isinstance(tasks_raw, list) else []
        if len(task_slices) > 6:
            return {"ok": False, "error": "tasks supports at most 6 parallel slices per spawn_agent call."}

        ok_mdl, resolved_model, mdl_err = self._resolve_model_choice(str(args.get("model") or ""))
        if not ok_mdl:
            return {"ok": False, "error": mdl_err}

        fork_from = str(args.get("fork") or "").strip().lower().lstrip("@")
        fork_msgs: list[dict[str, Any]] | None = None
        if fork_from:
            src_ag = self.store.get_agent(self.campaign_id, fork_from)
            if src_ag is None:
                return {"ok": False, "error": f"Cannot fork from unknown agent {fork_from!r}."}
            fork_msgs = list(src_ag.get("messages") or [])

        max_turns = max(8, min(60, int(args.get("max_turns_per_wake", 36))))
        team_cfg = dict((self.challenge.get("team") or {}) if isinstance(self.challenge, dict) else {})
        max_active = max(2, int(team_cfg.get("max_active_subagents", 10)))

        existing_agents = {str(a["name"]).lower(): a for a in self.store.list_agents(self.campaign_id)}
        active_count = sum(1 for n, a in existing_agents.items() if n != "lead" and a.get("state") != "killed")

        targets_to_spawn: list[tuple[str, str]] = []
        if task_slices:
            for idx, sl in enumerate(task_slices, 1):
                sname = f"{base_name}-{idx}"
                sbrief = f"{brief}\n\n### Assigned Slice ({idx}/{len(task_slices)})\n{sl}"
                targets_to_spawn.append((sname, sbrief))
        else:
            targets_to_spawn.append((base_name, brief))

        for sname, _ in targets_to_spawn:
            if not _SUBAGENT_NAME_RE.match(sname) or sname in _RESERVED_AGENT_NAMES or sname.startswith("lead-"):
                return {
                    "ok": False,
                    "error": f"Invalid subagent name {sname!r}: use 2-24 chars of lowercase a-z, 0-9, '-' or '_', and avoid reserved names.",
                }
            if sname in existing_agents:
                st = existing_agents[sname].get("state")
                hint = (
                    f"Use `send_to_agent(name={sname!r}, ...)` to reuse it!"
                    if st != "killed"
                    else f"Agent {sname!r} was retired; choose a new name (e.g. '{sname}-v2') to inspect/continue its files."
                )
                return {"ok": False, "error": f"Agent {sname!r} already exists (state={st}). {hint}"}

        if active_count + len(targets_to_spawn) > max_active:
            return {
                "ok": False,
                "error": (
                    f"Active subagent cap reached ({active_count} active + {len(targets_to_spawn)} new > cap {max_active}). "
                    f"Call `kill_agent` to retire falsified/completed subagents or `send_to_agent` to reuse an active one."
                ),
            }

        camp_now = self.store.get_campaign(self.campaign_id)
        challenge_obj = (camp_now.get("challenge") if camp_now else None) or self.challenge
        latest_seq = self.store.latest_board_seq(self.campaign_id)
        spawned_info: list[dict[str, Any]] = []

        for sname, sbrief in targets_to_spawn:
            owned = f"workers/{sname}"
            (self.workspace_dir / owned).mkdir(parents=True, exist_ok=True)
            sys_p = build_dynamic_subagent_prompt(
                name=sname,
                role_title=role_title,
                brief=sbrief,
                isolation_mode=isolation,
                owned_dir=owned,
                max_turns_per_wake=max_turns,
                challenge=challenge_obj,
            )
            self.store.register_agent(
                self.campaign_id,
                name=sname,
                role="subagent",
                role_title=role_title,
                isolation_mode=isolation,
                model_alias=resolved_model,
                owned_dir=owned,
                max_turns_per_wake=max_turns,
                system_prompt=sys_p,
                initial_messages=[dict(m) for m in fork_msgs] if fork_msgs else None,
            )
            # Start read cursor near current head so newly spawned workers focus on their brief instead of 200 old posts
            start_cursor = latest_seq if isolation == "clean_room" else max(0, latest_seq - 6)
            self.store.update_agent(self.campaign_id, sname, last_board_seq_read=start_cursor)

            if isolation == "clean_room":
                post = self.store.post_board_message(
                    self.campaign_id,
                    author=self.agent_name,
                    mentions=[],
                    kind="redteam",
                    body=(
                        f"**[SPAWNED CLEAN-ROOM SUBAGENT `@{sname}` — {role_title}]** "
                        f"(`owned_dir={owned}/`, `model={resolved_model or 'default'}`)\n\n{sbrief}"
                    ),
                )
                wake_reason = f"Clean-room assignment from @lead: {sbrief[:420]}"
            else:
                post = self.store.post_board_message(
                    self.campaign_id,
                    author=self.agent_name,
                    mentions=[sname],
                    kind="update",
                    body=(
                        f"@{sname} **[SPAWNED — {role_title}]** "
                        f"(`owned_dir={owned}/`, `isolation={isolation}`, `model={resolved_model or 'default'}`)\n\n{sbrief}"
                    ),
                )
                wake_reason = f"Initial assignment from @lead (#{post['seq']})"
            self.posted_this_wake = True
            self.store.update_agent(self.campaign_id, self.agent_name, last_board_seq_read=post["seq"])
            self.store.enqueue_wake(
                self.campaign_id,
                sname,
                reason=wake_reason,
                triggered_by_seq=post["seq"],
                priority=4,
            )
            self.store.log_event(
                self.campaign_id,
                "subagent_spawned",
                agent_name=sname,
                detail={"role_title": role_title, "isolation": isolation, "model": resolved_model, "fork": fork_from},
            )
            spawned_info.append(
                {
                    "name": sname,
                    "role_title": role_title,
                    "owned_dir": owned,
                    "isolation": isolation,
                    "model": resolved_model or "default",
                    "board_seq": post["seq"],
                }
            )

        return {"ok": True, "spawned": spawned_info}

    def _tool_send_to_agent(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.is_lead:
            return {"ok": False, "error": "Only @lead may call send_to_agent."}
        target = str(args.get("name") or "").strip().lower().lstrip("@")
        message = str(args.get("message") or "").strip()
        reset_ctx = bool(args.get("reset_context", False))
        if not target or not message:
            return {"ok": False, "error": "Both 'name' and 'message' are required."}
        if target == "lead":
            return {"ok": False, "error": "Cannot send_to_agent to 'lead' itself."}
        ag = self.store.get_agent(self.campaign_id, target)
        if ag is None:
            return {"ok": False, "error": f"Unknown subagent {target!r}. Call list_agents or spawn_agent."}
        if ag.get("state") == "killed":
            return {
                "ok": False,
                "error": f"Subagent @{target} is retired/killed. Spawn a fresh subagent (it can read `workers/{target}/`) or pick an active subagent.",
            }
        if reset_ctx:
            msgs = list(ag.get("messages") or [])
            if msgs:
                self.store.update_agent(self.campaign_id, target, messages=[msgs[0]])
            self.store.log_event(self.campaign_id, "subagent_context_reset", agent_name=target)

        t_iso = str(ag.get("isolation_mode") or "standard")
        if t_iso == "clean_room":
            post = self.store.post_board_message(
                self.campaign_id,
                author=self.agent_name,
                mentions=[],
                kind="redteam",
                body=f"**[FOLLOW-UP TO CLEAN-ROOM `@{target}`]**\n\n{message}",
            )
            wreason = f"Follow-up from @lead: {message[:420]}"
        else:
            post = self.store.post_board_message(
                self.campaign_id,
                author=self.agent_name,
                mentions=[target],
                kind="update",
                body=f"@{target} **[LEAD DIRECTIVE]**\n\n{message}",
            )
            wreason = f"Directive from @lead (#{post['seq']})"
        self.posted_this_wake = True
        self.store.update_agent(self.campaign_id, self.agent_name, last_board_seq_read=post["seq"])
        self.store.enqueue_wake(
            self.campaign_id,
            target,
            reason=wreason,
            triggered_by_seq=post["seq"],
            priority=4,
        )
        return {"ok": True, "target": target, "board_seq": post["seq"], "context_reset": reset_ctx}

    def _tool_kill_agent(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.is_lead:
            return {"ok": False, "error": "Only @lead may call kill_agent."}
        raw_names: list[str] = []
        if args.get("name"):
            raw_names.append(str(args["name"]))
        if isinstance(args.get("names"), list):
            raw_names.extend(str(x) for x in args["names"] if x)
        targets = sorted({n.strip().lower().lstrip("@") for n in raw_names if n.strip()})
        reason = str(args.get("reason") or "retired by @lead").strip()
        force = bool(args.get("force", False))
        if not targets:
            return {"ok": False, "error": "Provide 'name' or 'names' to kill_agent."}
        killed: list[str] = []
        skipped: list[str] = []
        busy_active: list[dict[str, Any]] = []
        now_ts = time.time()
        for t in targets:
            ag = self.store.get_agent(self.campaign_id, t)
            if ag is not None and ag.get("state") == "working" and not force:
                step_sec = max(0, int(now_ts - float(ag.get("updated_at") or now_ts)))
                busy_active.append(
                    {
                        "name": t,
                        "activity": ag.get("current_activity") or "working",
                        "active_step_seconds": step_sec,
                    }
                )
                continue
            if self.store.kill_agent(self.campaign_id, t, reason=reason):
                killed.append(t)
            else:
                skipped.append(t)
        if killed:
            post = self.store.post_board_message(
                self.campaign_id,
                author=self.agent_name,
                mentions=[],
                kind="final",
                body=(
                    f"**[SUBAGENT RETIRED]** {', '.join('`@' + k + '`' for k in killed)} — {reason} "
                    f"*(files in `workers/<name>/` remain preserved on disk)*."
                ),
            )
            self.store.update_agent(self.campaign_id, self.agent_name, last_board_seq_read=post["seq"])
        out: dict[str, Any] = {"ok": len(killed) > 0, "killed": killed, "skipped": skipped, "reason": reason}
        if busy_active:
            out["busy_not_killed"] = busy_active
            out["note"] = (
                "Refused to kill actively `working` subagent(s) mid-turn (deep reasoning models or solver runs can legitimately stream for several minutes per turn). "
                "Call `wait_for_agents` to let their current turn finish, or pass `force=true` ONLY if their entire mathematical track was already proven dead."
            )
            if not killed:
                out["error"] = out["note"]
        return out

    def _tool_switch_model(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.is_lead:
            return {"ok": False, "error": "Only @lead may call switch_model."}
        target = str(args.get("name") or "").strip().lower().lstrip("@")
        req_model = str(args.get("model") or "").strip()
        reason = str(args.get("reason") or "").strip()
        if not target or not req_model:
            return {"ok": False, "error": "Both 'name' and 'model' are required."}
        ag = self.store.get_agent(self.campaign_id, target)
        if ag is None:
            return {"ok": False, "error": f"Unknown agent {target!r}."}
        if ag.get("state") == "killed":
            return {"ok": False, "error": f"Agent @{target} is killed and cannot switch models."}
        ok_mdl, resolved_model, mdl_err = self._resolve_model_choice(req_model)
        if not ok_mdl:
            return {"ok": False, "error": mdl_err}
        self.store.update_agent(self.campaign_id, target, model_alias=resolved_model)
        self.store.log_event(
            self.campaign_id,
            "agent_model_switched",
            agent_name=target,
            detail={"model": resolved_model or "default", "reason": reason[:200]},
        )
        return {"ok": True, "name": target, "model": resolved_model or "default", "reason": reason}

    def _tool_list_agents(self, args: dict[str, Any]) -> dict[str, Any]:
        agents = self.store.list_agents(self.campaign_id)
        camp = self.store.get_campaign(self.campaign_id) or {}
        team_cfg = dict((self.challenge.get("team") or {}) if isinstance(self.challenge, dict) else {})
        max_active = max(2, int(team_cfg.get("max_active_subagents", 10)))
        subagents = [a for a in agents if a["name"] != "lead"]
        active_cnt = sum(1 for a in subagents if a.get("state") != "killed")
        return {
            "ok": True,
            "active_subagents": active_cnt,
            "max_active_subagents": max_active,
            "available_models": self.available_models,
            "budget": {
                "used_model_calls": camp.get("used_model_calls"),
                "max_model_calls": camp.get("max_model_calls"),
                "used_tool_calls": camp.get("used_tool_calls"),
                "max_tool_calls": camp.get("max_tool_calls"),
                "oracle_passed": camp.get("oracle_passed"),
            },
            "agents": [
                {
                    "name": a["name"],
                    "role": a["role"],
                    "role_title": a.get("role_title") or a["role"],
                    "state": a["state"],
                    "isolation": a.get("isolation_mode") or "standard",
                    "model": a.get("model_alias") or "default",
                    "owned_dir": a["owned_dir"],
                    "wakes": a["wake_count"],
                    "turns": a["total_turns"],
                    "activity": a["current_activity"],
                    "seconds_since_last_step_update": max(0, int(time.time() - float(a.get("updated_at") or time.time()))),
                }
                for a in agents
            ],
        }

    def _tool_wait_for_agents(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._tool_park_and_wait(args)

    def _tool_park_and_wait(self, args: dict[str, Any]) -> dict[str, Any]:
        self.parked_this_wake = True
        self.park_summary = str(args.get("summary") or "").strip()
        return {"ok": True, "parked": True, "summary": self.park_summary}

    def _tool_web_search(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.enable_web_search or self.web_client is None:
            return {"ok": False, "error": "Web search is disabled for this campaign (enable_web_search=false)."}
        return self.web_client.search(
            query=str(args.get("query") or ""),
            source=str(args.get("source") or "auto"),
            domain=str(args.get("domain") or ""),
            paper_id=str(args.get("paper_id") or ""),
            max_results=int(args.get("max_results", 5)),
        )

    def _tool_web_fetch(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.enable_web_search or self.web_client is None:
            return {"ok": False, "error": "Web fetch is disabled for this campaign (enable_web_search=false)."}
        return self.web_client.fetch(
            url=str(args.get("url") or ""),
            max_chars=int(args.get("max_chars", 8000)),
            offset=int(args.get("offset", 0)),
            grep=str(args.get("grep") or ""),
            no_cache=bool(args.get("no_cache", False)),
        )
