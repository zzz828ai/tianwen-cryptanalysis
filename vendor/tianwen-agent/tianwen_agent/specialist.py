"""Persistent & Cold Fresh-Slate subagent execution engine with lossless 4-layer memory."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any, Callable

from .curriculum import format_active_stage_banner
from .llm_client import LLMTransportError, OpenAIChatClient, QuotaExhaustedError, describe_available_models
from .memory import (
    collect_memory_injection,
    format_memory_budget_status,
    parse_memory_hashes,
    serialize_memory_hashes,
)
from .oracle import PinnedOracle
from .skills import discover_skills
from .store import TianwenStore
from .tools import SpecialistToolkit
from .web_tools import WebResearchClient


def _serialized_chars(messages: list[dict[str, Any]]) -> int:
    return len(json.dumps(messages, ensure_ascii=False))


def strip_old_reasoning(messages: list[dict[str, Any]], *, keep_last_n: int = 8) -> list[dict[str, Any]]:
    """Strip reasoning_content from older assistant turns to stay lean while preserving active reasoning."""
    cutoff = max(1, len(messages) - keep_last_n)
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx < cutoff and msg.get("role") == "assistant" and "reasoning_content" in msg:
            cloned = dict(msg)
            cloned.pop("reasoning_content", None)
            out.append(cloned)
        else:
            out.append(msg)
    return out


def microcompact_old_tool_outputs(
    messages: list[dict[str, Any]],
    *,
    keep_recent: int = 12,
    min_tool_chars: int = 2400,
) -> tuple[list[dict[str, Any]], bool]:
    """Fold oversized stale tool outputs older than `keep_recent` messages without breaking tool_call pairs or recent KV tail."""
    if len(messages) <= keep_recent + 2:
        return messages, False
    cutoff = len(messages) - keep_recent
    changed = False
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx > 0 and idx < cutoff and msg.get("role") == "tool":
            content = str(msg.get("content") or "")
            if len(content) >= min_tool_chars and not content.startswith("[MICROCOMPACTED tool output:"):
                preview = " ".join(content[:160].split())
                cloned = dict(msg)
                cloned["content"] = (
                    f"[MICROCOMPACTED tool output: originally {len(content)} chars; "
                    f"preview={preview!r} — re-read file or re-run if needed]"
                )
                out.append(cloned)
                changed = True
                continue
        out.append(msg)
    return out, changed


def safe_compact_messages(
    messages: list[dict[str, Any]],
    *,
    owned_dir: str,
    keep_recent: int = 12,
    threshold_chars: int = 260000,
    last_prompt_tokens: int = 0,
    threshold_tokens: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """Compact middle history ONLY at a clean 'user' boundary so tool_call/tool pairs are never orphaned.

    Prefers authoritative API `last_prompt_tokens` vs `threshold_tokens` when available, with a
    serialized-char safety ceiling (`threshold_chars`) as fallback.
    """
    if len(messages) <= keep_recent + 2:
        return messages, False
    if threshold_tokens > 0 and last_prompt_tokens > 0:
        needs_compact = (last_prompt_tokens > threshold_tokens) or (_serialized_chars(messages) > max(threshold_chars, threshold_tokens * 4))
    else:
        needs_compact = _serialized_chars(messages) > threshold_chars
    if not needs_compact:
        return messages, False

    system_msg = messages[0]
    body = messages[1:]
    target_start = max(0, len(body) - keep_recent)

    cut = None
    for i in range(target_start, len(body)):
        if body[i].get("role") == "user":
            cut = i
            break
    if cut is None:
        for i in range(target_start - 1, 0, -1):
            if body[i].get("role") == "user":
                cut = i
                break
    if cut is None or cut == 0:
        return messages, False

    dropped_turns = sum(1 for m in body[:cut] if m.get("role") == "assistant")
    dropped_tools = sum(1 for m in body[:cut] if m.get("role") == "tool")
    summary_msg = {
        "role": "user",
        "content": (
            f"[COMPACTED EARLIER HISTORY: {dropped_turns} earlier assistant turns and {dropped_tools} tool outputs "
            f"were compacted to preserve context headroom. Your files in `{owned_dir}/` (including "
            f"`{owned_dir}/CHECKPOINT_NOTES.md`), `shared/`, `memory/` files, and the full message board "
            f"remain intact on disk — read them anytime via `read_file` / `read_board`.]"
        ),
    }
    compacted = [system_msg, summary_msg] + body[cut:]
    return compacted, True


def _uses_preserved_thinking(llm_config: dict[str, Any], active_client: OpenAIChatClient) -> bool:
    """Return True when Preserved Thinking (`clear_thinking: false`) is active for this agent."""
    if not bool(llm_config.get("preserve_reasoning_content", True)):
        return False
    client_cfg = getattr(active_client, "config", None)
    thinking = (client_cfg.get("thinking") if isinstance(client_cfg, dict) else None) or llm_config.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") != "disabled":
        return thinking.get("clear_thinking") is False
    return False


def _recommended_skill_hint(
    role: str,
    wake_num: int,
    wake_reason: str,
    *,
    role_title: str = "",
    isolation_mode: str = "standard",
    extra_skills_dir: str | Path | None = None,
) -> str:
    """Event-driven progressive-disclosure hint nudging an installed skill when relevant."""
    avail = discover_skills(role=role, extra_skills_dir=extra_skills_dir)
    if role == "lead" and wake_num == 1 and "campaign-overview" in avail:
        return "\n- **Recommended Skill**: Call `load_skill('campaign-overview')` before launching your first wave."
    up = str(wake_reason or "").upper()
    title_low = str(role_title or "").lower()
    iso_low = str(isolation_mode or "standard").lower()
    if "CURRICULUM UNLOCKED" in up or "CURRICULUM ADVANCED" in up:
        sk = "curriculum-transfer" if "curriculum-transfer" in avail else "cryptanalytic-hypothesis"
        if sk in avail:
            return f"\n- **Optional Skill**: Call `load_skill('{sk}')` if useful to extract scalable primitives across stages."
    if "SYNTHESIS" in up or "COMPOSITE" in up:
        sk = "compositional-synthesis" if "compositional-synthesis" in avail else "cryptanalytic-hypothesis"
        if sk in avail:
            return f"\n- **Optional Skill**: `load_skill('{sk}')` if useful."
    if iso_low == "clean_room":
        sk = "paradigm-shift" if "paradigm-shift" in avail else "cryptanalytic-hypothesis"
        if sk in avail:
            return f"\n- **Optional Skill**: `load_skill('{sk}')` if useful before testing your probe."
    if wake_num == 1 and iso_low == "zero_import":
        sk = "scientific-verification" if "scientific-verification" in avail else "zero-import-verification"
        if sk in avail:
            return f"\n- **Optional Skill**: `load_skill('{sk}')` for double-blind verification & honest complexity accounting."
    if wake_num == 1 and any(tok in title_low for tok in ("engineer", "solver", "kernel", "impl", "systems")) and "compute-engineering" in avail:
        return "\n- **Optional Skill**: `load_skill('compute-engineering')` before building native solvers or running remote benchmarks."
    return ""


def _format_board_digest(messages: list[dict[str, Any]], *, max_chars: int = 18000) -> str:
    if not messages:
        return "(no unread board messages)"
    chunks: list[str] = []
    for m in messages:
        ment = " ".join(f"@{x}" for x in (m.get("mentions") or []))
        hdr = f"### #{m['seq']} [{m['author']}] ({m.get('kind', 'update')}) {ment}".strip()
        chunks.append(f"{hdr}\n{m['body']}")
    joined = "\n\n".join(chunks)
    if len(joined) <= max_chars:
        return joined
    return joined[: max_chars - 200] + "\n\n... [older unread messages truncated; call `read_board` for full history]"


def _quick_file_index(workspace_dir: Path, owned_dir: str, *, clean_room: bool = False) -> str:
    lines: list[str] = []
    subdirs = (owned_dir, "shared", "memory") if clean_room else (owned_dir, "shared", "memory", "results")
    for sub in subdirs:
        d = workspace_dir / sub
        if not d.is_dir():
            continue
        files = sorted(
            p.relative_to(workspace_dir).as_posix()
            for p in d.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and not p.name.startswith(".")
        )
        if clean_room and sub == "shared":
            files = [f for f in files if f == "shared/CHALLENGE.md"]
        if clean_room and sub == "memory":
            files = [f for f in files if f in ("memory/PRIMITIVES.md", "memory/GRAVEYARD.md", "memory/ASSUMPTIONS.md")]
        if files:
            shown = ", ".join(files[:20])
            extra = f" (+{len(files) - 20} more)" if len(files) > 20 else ""
            lines.append(f"- `{sub}/`: {shown}{extra}")
    return "\n".join(lines) if lines else "- (workspace directories initialized and empty)"


def _parse_tool_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {}


class SpecialistRunner:
    """Runs one wake sprint for `@lead` or a dynamically spawned subagent."""

    def __init__(
        self,
        *,
        store: TianwenStore,
        client: OpenAIChatClient,
        campaign_id: str,
        workspace_dir: Path,
        oracle: PinnedOracle | None,
        worker_python: str | None = None,
        llm_config: dict[str, Any],
        model_clients: dict[str, OpenAIChatClient] | None = None,
        max_concurrent_solvers: int = 14,
        enable_shell: bool = False,
        enable_web_search: bool = False,
        web_client: WebResearchClient | None = None,
        compute_cfg: dict[str, Any] | None = None,
        challenge: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self.model_clients = dict(model_clients or {})
        self.campaign_id = campaign_id
        self.workspace_dir = workspace_dir
        self.oracle = oracle
        self.worker_python = worker_python
        self.llm_config = llm_config
        self.max_concurrent_solvers = int(max_concurrent_solvers)
        self.enable_shell = bool(enable_shell)
        self.enable_web_search = bool(enable_web_search)
        self.web_client = web_client
        self.compute_cfg = dict(compute_cfg or {})
        self.challenge = dict(challenge or {})

    def _client_for(self, model_alias: str = "") -> OpenAIChatClient:
        if model_alias and model_alias in self.model_clients:
            return self.model_clients[model_alias]
        return self.client

    def _reasoning_effort_for(
        self,
        agent_name: str,
        role: str,
        wake_count: int,
        turn_idx: int,
        max_turns: int,
        *,
        model_alias: str = "",
        isolation_mode: str = "standard",
    ) -> str:
        models_map = self.llm_config.get("models") or {}
        if model_alias and isinstance(models_map.get(model_alias), dict):
            meff = models_map[model_alias].get("reasoning_effort")
            if meff:
                return str(meff)
        role_map = self.llm_config.get("role_reasoning_effort") or {}
        if agent_name in role_map:
            return str(role_map[agent_name])
        if role in role_map:
            return str(role_map[role])
        if wake_count == 1 and turn_idx == 0 and isolation_mode != "clean_room":
            t0_eff = str(self.llm_config.get("turn0_reasoning_effort") or "").strip()
            if t0_eff:
                return t0_eff
        if turn_idx >= max_turns - 2:
            return str(self.llm_config.get("wrapup_reasoning_effort", "max"))
        return str(self.llm_config.get("default_reasoning_effort", "max"))

    def run_wake(
        self,
        *,
        agent_name: str,
        wake_reason: str,
        cancelled: Callable[[], bool],
    ) -> dict[str, Any]:
        agent = self.store.get_agent(self.campaign_id, agent_name)
        if agent is None:
            raise RuntimeError(f"Unknown agent '{agent_name}'")
        campaign = self.store.get_campaign(self.campaign_id)
        if campaign is None:
            raise RuntimeError(f"Unknown campaign '{self.campaign_id}'")
        challenge = self.challenge or campaign.get("challenge") or {}

        role = str(agent["role"])
        isolation_mode = str(agent.get("isolation_mode") or "standard").strip().lower()
        model_alias = str(agent.get("model_alias") or "").strip()
        owned_dir = str(agent["owned_dir"])
        max_turns = int(agent["max_turns_per_wake"])
        wake_num = int(agent["wake_count"])
        messages: list[dict[str, Any]] = list(agent["messages"])
        active_client = self._client_for(model_alias=model_alias)
        client_cfg = getattr(active_client, "config", None)
        eff_cfg = client_cfg if isinstance(client_cfg, dict) and client_cfg else self.llm_config

        is_clean_room = isolation_mode == "clean_room"
        if is_clean_room:
            messages = [messages[0]]
            self.store.log_event(
                self.campaign_id,
                "clean_room_fresh_slate_reset",
                agent_name=agent_name,
                detail={"wake": wake_num, "model": active_client.model, "reason": wake_reason[:160]},
            )
        else:
            keep_recent = int(eff_cfg.get("keep_recent_messages", self.llm_config.get("keep_recent_messages", 12)))
            threshold_chars = int(eff_cfg.get("compact_threshold_chars", self.llm_config.get("compact_threshold_chars", 900000)))
            threshold_tokens = int(eff_cfg.get("compact_threshold_tokens", self.llm_config.get("compact_threshold_tokens", 0)))
            micro_tokens = int(
                eff_cfg.get("microcompact_threshold_tokens")
                or self.llm_config.get("microcompact_threshold_tokens")
                or (int(threshold_tokens * 0.75) if threshold_tokens > 0 else 0)
            )
            micro_chars = int(
                eff_cfg.get("microcompact_threshold_chars")
                or self.llm_config.get("microcompact_threshold_chars")
                or int(threshold_chars * 0.75)
            )
            last_pt = self.store.latest_agent_prompt_tokens(self.campaign_id, agent_name)
            needs_micro = (
                (micro_tokens > 0 and last_pt > micro_tokens)
                or (_serialized_chars(messages) > micro_chars)
            )
            if needs_micro:
                messages, micro_done = microcompact_old_tool_outputs(
                    messages,
                    keep_recent=keep_recent,
                    min_tool_chars=int(eff_cfg.get("microcompact_min_tool_chars", self.llm_config.get("microcompact_min_tool_chars", 2400))),
                )
                if micro_done:
                    self.store.log_event(
                        self.campaign_id,
                        "history_microcompacted",
                        agent_name=agent_name,
                        detail={"wake": wake_num, "last_prompt_tokens": last_pt},
                    )
            messages, compacted = safe_compact_messages(
                messages,
                owned_dir=owned_dir,
                keep_recent=keep_recent,
                threshold_chars=threshold_chars,
                last_prompt_tokens=last_pt,
                threshold_tokens=threshold_tokens,
            )
            if compacted:
                self.store.log_event(
                    self.campaign_id,
                    "history_compacted",
                    agent_name=agent_name,
                    detail={"wake": wake_num, "last_prompt_tokens": last_pt, "threshold_tokens": threshold_tokens},
                )

        # Collect unread board messages (strictly isolated for `clean_room` subagents)
        last_seq_read = int(agent["last_board_seq_read"])
        latest_seq = self.store.latest_board_seq(self.campaign_id)
        if is_clean_room:
            if "Operator message" in wake_reason:
                recent = self.store.get_board_messages(self.campaign_id, since_seq=max(0, latest_seq - 5), limit=5)
                unread = [m for m in recent if str(m.get("author")) == "operator"]
            else:
                unread = []
            board_since = latest_seq
            new_seq_read = latest_seq
        else:
            board_since = last_seq_read
            unread = self.store.get_board_messages(self.campaign_id, since_seq=last_seq_read, limit=40)
            new_seq_read = max((m["seq"] for m in unread), default=last_seq_read)

        # Lossless 4-layer structured memory injection
        prev_hashes = {} if is_clean_room else parse_memory_hashes(agent.get("last_knowledge_hash"))
        memory_section, updated_hashes = collect_memory_injection(
            self.workspace_dir,
            clean_room=is_clean_room,
            last_hashes=prev_hashes,
            force_all=(wake_num == 1 or is_clean_room),
        )
        new_kc_hash = serialize_memory_hashes(updated_hashes)

        file_idx = _quick_file_index(self.workspace_dir, owned_dir, clean_room=is_clean_room)
        budget_line = (
            f"Campaign budget: model_calls={campaign['used_model_calls']}/{campaign['max_model_calls']}, "
            f"tool_calls={campaign['used_tool_calls']}/{campaign['max_tool_calls']}, "
            f"oracle_passed={campaign['oracle_passed']}."
        )
        stage_banner = format_active_stage_banner(
            challenge,
            stage_idx=int(campaign.get("curriculum_stage_idx") or 0),
            used_calls=int(campaign["used_model_calls"]),
            stage_start_calls=int(campaign.get("curriculum_stage_start_calls") or 0),
            total_max_calls=int(campaign["max_model_calls"]),
        )

        mode_banner = ""
        if is_clean_room:
            mode_banner = (
                "\n- **COLD FRESH-SLATE CLEAN-ROOM MODE**: Your history was cleared and active-track board chatter "
                "is intentionally withheld so you are uncontaminated by sunk-cost groupthink. Pick at least one shared "
                f"assumption from `memory/ASSUMPTIONS.md`, invert or discard it, recombine lemmas from `memory/PRIMITIVES.md`, "
                f"test your orthogonal formulation with real executable code in `{owned_dir}/`, and pitch your verified "
                "result via `post_board(kind='redteam', ...)`!\n"
            )

        board_block = ""
        if is_clean_room:
            if unread:
                board_block = f"\n\n### Direct Operator Directive\n{_format_board_digest(unread)}"
        else:
            board_block = f"\n\n### Unread Message Board Updates (`seq > {board_since}`)\n{_format_board_digest(unread)}"

        team_cfg = challenge.get("team") or {}
        skill_hint = _recommended_skill_hint(
            role,
            wake_num,
            wake_reason,
            role_title=str(agent.get("role_title") or ""),
            isolation_mode=isolation_mode,
            extra_skills_dir=team_cfg.get("extra_skills_dir"),
        )

        memory_budget_block = ""
        if role == "lead":
            btxt = format_memory_budget_status(self.workspace_dir)
            if btxt:
                memory_budget_block = f"\n\n{btxt}"

        lead_roster_block = ""
        if role == "lead":
            all_ags = self.store.list_agents(self.campaign_id)
            now_ts = time.time()
            sub_rows = []
            for a in all_ags:
                if a["name"] == "lead":
                    continue
                step_s = max(0, int(now_ts - float(a.get("updated_at") or now_ts)))
                act_str = str(a["current_activity"])
                if a["state"] == "working":
                    act_str = f"{act_str} (actively executing current turn for {step_s}s — NOT stalled)"
                sub_rows.append(
                    f"- `@{a['name']}` ({a.get('role_title') or a['role']}) | state=`{a['state']}` | "
                    f"iso=`{a.get('isolation_mode') or 'standard'}` | model=`{a.get('model_alias') or 'default'}` | "
                    f"wakes={a['wake_count']} turns={a['total_turns']} | dir=`{a['owned_dir']}/` | act=`{act_str}`"
                )
            roster_txt = "\n".join(sub_rows) if sub_rows else "- *(No subagents spawned yet — call `spawn_agent` to launch your initial research & verification team!)*"
            plan_nudge = ""
            active_subs = {str(a["name"]) for a in all_ags if a["name"] != "lead" and a.get("state") != "killed"}
            killed_subs = {str(a["name"]) for a in all_ags if a.get("state") == "killed"}
            plan_path = self.workspace_dir / "shared" / "plan.json"
            if active_subs:
                if not plan_path.is_file():
                    plan_nudge = "\n- **[OVERVIEW MISSING]**: Write `shared/plan.json` (`goal`, `tasks`, `threads`) before `wait_for_agents` so the Web Console Overview stays current."
                else:
                    try:
                        p_obj = json.loads(plan_path.read_text(encoding="utf-8"))
                        p_tasks = set((p_obj.get("tasks") or {}).keys()) if isinstance(p_obj, dict) else set()
                        if (p_tasks & killed_subs) or not (active_subs <= p_tasks):
                            plan_nudge = "\n- **[OVERVIEW OUT OF SYNC]**: `shared/plan.json` still lists retired subagents or omits newly spawned ones—refresh `shared/plan.json` before `wait_for_agents`."
                    except Exception:
                        pass
            lead_roster_block = f"\n\n### Current Subagent Roster\n{roster_txt}{plan_nudge}"

        action_footer = (
            "Review subagent outputs, workspace files, and `memory/` layers. Spawn, message (`send_to_agent`), "
            "or retire (`kill_agent`) subagents as needed, then call `wait_for_agents` to let them execute in parallel."
            if role == "lead"
            else (
                f"Act directly with your tools now. Write/run real code in `{owned_dir}/` to make concrete progress, "
                f"share code-backed results via `post_board` with targeted `@mentions`, and call `park_and_wait` when ready to sleep."
            )
        )

        wake_prompt = (
            f"## Wake #{wake_num} for `{agent_name}`\n"
            f"- **Trigger**: {wake_reason}\n"
            f"- **{budget_line}**\n"
            f"- **Max turns this wake**: {max_turns}"
            f"{stage_banner}"
            f"{skill_hint}"
            f"{mode_banner}"
            f"{lead_roster_block}"
            f"{board_block}"
            f"{memory_budget_block}\n\n"
            f"### Workspace Files\n"
            f"{file_idx}"
            f"{memory_section}\n\n"
            f"{action_footer}"
        )
        messages.append({"role": "user", "content": wake_prompt})
        self.store.update_agent(
            self.campaign_id,
            agent_name,
            messages=messages,
            last_board_seq_read=new_seq_read,
            last_knowledge_hash=new_kc_hash,
            current_activity="thinking",
        )

        toolkit = SpecialistToolkit(
            store=self.store,
            campaign_id=self.campaign_id,
            workspace_dir=self.workspace_dir,
            agent_name=agent_name,
            role=role,
            owned_dir=owned_dir,
            oracle=self.oracle,
            worker_python=self.worker_python,
            max_concurrent_solvers=self.max_concurrent_solvers,
            enable_shell=self.enable_shell,
            enable_web_search=self.enable_web_search,
            web_client=self.web_client,
            compute_cfg=self.compute_cfg,
            challenge=challenge,
            isolation_mode=isolation_mode,
            available_models=describe_available_models(self.llm_config),
        )
        tool_defs = toolkit.tool_definitions()
        preserve_rc = bool(eff_cfg.get("preserve_reasoning_content", self.llm_config.get("preserve_reasoning_content", True)))
        continue_on_len = bool(eff_cfg.get("continue_on_length_truncation", self.llm_config.get("continue_on_length_truncation", True)))
        max_len_cont = max(0, int(eff_cfg.get("max_length_continuations", self.llm_config.get("max_length_continuations", 3))))
        length_continuations = 0
        nudge_sent = False
        turns_executed = 0
        stop_reason = "completed"
        live_seq_read = new_seq_read

        def _reserve() -> bool:
            ok, _, _ = self.store.try_reserve_llm_call(self.campaign_id, agent_name)
            return ok

        def _refund() -> None:
            self.store.refund_rejected_llm_call(self.campaign_id, agent_name)

        def _make_on_attempt(t_num: int, eff_val: str):
            def _on_attempt(rec: dict[str, Any]) -> None:
                self.store.record_llm_call(
                    self.campaign_id,
                    agent_name=agent_name,
                    wake_num=wake_num,
                    turn_num=t_num,
                    model=str(rec.get("model") or active_client.model),
                    reasoning_effort=str(rec.get("reasoning_effort") or eff_val),
                    status=str(rec.get("status") or "error"),
                    http_version=str(rec.get("http_version") or ""),
                    prompt_tokens=int(rec.get("prompt_tokens") or 0),
                    cached_tokens=int(rec.get("cached_tokens") or 0),
                    completion_tokens=int(rec.get("completion_tokens") or 0),
                    reasoning_tokens=int(rec.get("reasoning_tokens") or 0),
                    finish_reason=str(rec.get("finish_reason") or ""),
                    elapsed_sec=float(rec.get("elapsed_sec") or 0.0),
                    error=str(rec.get("error") or ""),
                )
            return _on_attempt

        for turn_idx in range(max_turns):
            if cancelled():
                stop_reason = "cancelled"
                break
            ag_live = self.store.get_agent(self.campaign_id, agent_name)
            if ag_live is not None and ag_live.get("state") == "killed":
                stop_reason = "killed"
                break
            camp_now = self.store.get_campaign(self.campaign_id)
            if camp_now is None or camp_now["paused"] or camp_now["status"] == "stopped":
                stop_reason = "paused"
                break
            if int(camp_now["used_model_calls"]) >= int(camp_now["max_model_calls"]):
                stop_reason = "budget_exhausted"
                break

            effort = self._reasoning_effort_for(
                agent_name,
                role,
                wake_num,
                turn_idx,
                max_turns,
                model_alias=model_alias,
                isolation_mode=isolation_mode,
            )
            turn_tool_choice = None
            turn_max_tokens = None
            if turn_idx == 0:
                tc_cfg = eff_cfg.get("turn0_tool_choice", self.llm_config.get("turn0_tool_choice"))
                if tc_cfg:
                    turn_tool_choice = str(tc_cfg)
                t0_mt = eff_cfg.get("turn0_max_tokens", self.llm_config.get("turn0_max_tokens"))
                if t0_mt is not None and int(t0_mt) > 0:
                    turn_max_tokens = int(t0_mt)
            self.store.update_agent(
                self.campaign_id,
                agent_name,
                current_activity=f"llm:t{turn_idx + 1}/{max_turns}({active_client.model}:{effort})",
            )

            try:
                resp = active_client.chat(
                    messages=messages,
                    tools=tool_defs,
                    reasoning_effort=effort,
                    tool_choice=turn_tool_choice,
                    max_tokens=turn_max_tokens,
                    cancelled=cancelled,
                    reserve_call=_reserve,
                    refund_call=_refund,
                    on_attempt_result=_make_on_attempt(turn_idx + 1, effort),
                )
            except QuotaExhaustedError as exc:
                stop_reason = f"quota_exhausted:{exc}"
                self.store.log_event(
                    self.campaign_id,
                    "quota_exhausted",
                    agent_name=agent_name,
                    detail={"wake": wake_num, "turn": turn_idx + 1, "model": active_client.model, "error": str(exc)},
                )
                break
            except LLMTransportError as exc:
                stop_reason = f"llm_error:{exc}"
                self.store.log_event(
                    self.campaign_id,
                    "specialist_llm_error",
                    agent_name=agent_name,
                    detail={"wake": wake_num, "turn": turn_idx + 1, "model": active_client.model, "error": str(exc)},
                )
                break

            turns_executed += 1
            asst_msg = dict(resp.message)
            if not preserve_rc:
                asst_msg.pop("reasoning_content", None)
            messages.append(asst_msg)

            tool_calls = asst_msg.get("tool_calls") or []
            if tool_calls:
                called_board_read = False
                for tc in tool_calls:
                    tc_id = str(tc.get("id") or f"call_{turn_idx}")
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "")
                    if fn_name in ("read_board", "post_board"):
                        called_board_read = True
                    fn_args = _parse_tool_args(fn.get("arguments"))
                    toolkit.current_wake_num = wake_num
                    toolkit.current_turn_num = turn_idx + 1
                    toolkit.wrapup_only = False
                    tool_out = toolkit.execute(fn_name, fn_args)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": tool_out,
                        }
                    )

                # Mid-wake Live Board Peek (disabled for `clean_room`, and restricted to critical system/operator
                # notices during initial deep-dive wakes when `phase1_quiet_initial_wake` is enabled)
                team_cfg = dict((challenge.get("team") or {}) if isinstance(challenge, dict) else {})
                quiet_phase1 = (
                    bool(team_cfg.get("phase1_quiet_initial_wake", False))
                    and (
                        wake_num <= 1
                        or any(tag in wake_reason.upper() for tag in ("INITIAL ASSIGNMENT", "CURRICULUM UNLOCKED", "CURRICULUM ADVANCED"))
                    )
                )
                if not toolkit.parked_this_wake and not is_clean_room:
                    latest_seq_now = self.store.latest_board_seq(self.campaign_id)
                    if called_board_read:
                        live_seq_read = max(live_seq_read, latest_seq_now)
                    elif latest_seq_now > live_seq_read:
                        fresh = self.store.get_board_messages(
                            self.campaign_id, since_seq=live_seq_read, limit=8
                        )
                        if fresh:
                            if quiet_phase1:
                                crit_posts = [
                                    m for m in fresh
                                    if str(m.get("author")) in ("operator", "oracle", "coordinator")
                                    or "ORACLE CERTIFIED" in str(m.get("body") or "")
                                    or "[CURRICULUM" in str(m.get("body") or "")
                                ]
                                if crit_posts:
                                    live_seq_read = max(live_seq_read, max(int(m["seq"]) for m in crit_posts))
                                    peek_lines = [
                                        f"- #{m['seq']} @{m['author']} [{m['kind']}]: "
                                        + " ".join(str(m.get("body") or "").split())[:220]
                                        for m in crit_posts
                                    ]
                                    messages[-1]["content"] = (
                                        str(messages[-1]["content"])
                                        + "\n\n[CRITICAL STAGE / OPERATOR NOTICE]\n"
                                        + "\n".join(peek_lines)
                                    )
                            else:
                                live_seq_read = max(live_seq_read, max(int(m["seq"]) for m in fresh))
                                peer_posts = [m for m in fresh if str(m.get("author")) != agent_name]
                                if peer_posts:
                                    peek_lines = [
                                        f"- #{m['seq']} @{m['author']} [{m['kind']}]: "
                                        + " ".join(str(m.get("body") or "").split())[:220]
                                        for m in peer_posts
                                    ]
                                    messages[-1]["content"] = (
                                        str(messages[-1]["content"])
                                        + "\n\n[LIVE BOARD UPDATE — READ BEFORE DUPLICATING WORK]\n"
                                        + "\n".join(peek_lines)
                                        + "\n(Call read_board(since_seq=...) if you need full details; pivot immediately if a peer already settled your question.)"
                                    )

                self.store.update_agent(
                    self.campaign_id,
                    agent_name,
                    messages=messages,
                    last_board_seq_read=live_seq_read,
                    total_turns=int(agent["total_turns"]) + turns_executed,
                )

                if toolkit.parked_this_wake:
                    stop_reason = "parked"
                    break

                if turn_idx == max_turns - 3 and not toolkit.posted_this_wake:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "[SPRINT NOTICE: 2 turns left in this wake. Save your progress to "
                                f"`{owned_dir}/CHECKPOINT_NOTES.md`, post any verified findings or peer questions via "
                                "`post_board` with `@mentions`, and call `park_and_wait`.]"
                            ),
                        }
                    )
                continue

            self.store.update_agent(
                self.campaign_id,
                agent_name,
                messages=messages,
                total_turns=int(agent["total_turns"]) + turns_executed,
            )
            if (
                resp.finish_reason == "length"
                and continue_on_len
                and length_continuations < max_len_cont
                and turn_idx < max_turns - 1
            ):
                length_continuations += 1
                self.store.log_event(
                    self.campaign_id,
                    "output_token_continuation",
                    agent_name=agent_name,
                    detail={"wake": wake_num, "turn": turn_idx + 1, "continuation": length_continuations},
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Output token limit hit. Resume directly — no apology, no recap of what you were doing. "
                            "Pick up mid-thought if that is where the cut happened. Break remaining work into smaller tool-backed steps."
                        ),
                    }
                )
                continue

            if not toolkit.posted_this_wake and not nudge_sent and turn_idx < max_turns - 1:
                nudge_sent = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Remember: teammates only see what you write to disk or share via `post_board`. "
                            "If you have code-backed findings or next questions, call `post_board` with `@mentions`; "
                            "otherwise call `park_and_wait` cleanly."
                        ),
                    }
                )
                continue

            stop_reason = "text_stop"
            break

        # Mandatory Wrap-up Grace Turn: if turn cap was exhausted before posting/parking, force 1 restricted wrap-up turn
        # so finished code-backed findings are never lost silently on turn cap.
        camp_post = self.store.get_campaign(self.campaign_id)
        allow_grace = (
            bool(self.llm_config.get("enable_wrapup_grace_turn", True))
            and stop_reason == "completed"
            and not toolkit.parked_this_wake
            and not toolkit.posted_this_wake
            and not cancelled()
            and camp_post is not None
            and not camp_post["paused"]
            and camp_post["status"] != "stopped"
            and int(camp_post["used_model_calls"]) < int(camp_post["max_model_calls"])
        )
        if allow_grace:
            wrap_tools = toolkit.wrapup_tool_definitions()
            wrap_effort = self._reasoning_effort_for(
                agent_name,
                role,
                wake_num,
                max_turns,
                max_turns,
                model_alias=model_alias,
                isolation_mode=isolation_mode,
            )
            self.store.log_event(
                self.campaign_id,
                "wrapup_grace_turn",
                agent_name=agent_name,
                detail={"wake": wake_num, "turns_executed": turns_executed},
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"[FINAL WRAP-UP GRACE TURN — TOOL ACCESS RESTRICTED]: You hit your {max_turns}-turn cap before "
                        f"sharing your work. Only checkpoint/board/park tools are available in this final turn. "
                        f"Immediately save concise notes to `{owned_dir}/CHECKPOINT_NOTES.md` and/or publish your "
                        f"verified findings via `post_board` (with `@mentions`), then call `park_and_wait`."
                    ),
                }
            )
            self.store.update_agent(
                self.campaign_id,
                agent_name,
                current_activity=f"llm:wrapup({active_client.model}:{wrap_effort})",
            )
            try:
                wrap_resp = active_client.chat(
                    messages=messages,
                    tools=wrap_tools,
                    reasoning_effort=wrap_effort,
                    tool_choice="required" if wrap_tools else None,
                    cancelled=cancelled,
                    reserve_call=_reserve,
                    refund_call=_refund,
                    on_attempt_result=_make_on_attempt(max_turns + 1, wrap_effort),
                )
                turns_executed += 1
                wrap_msg = dict(wrap_resp.message)
                if not preserve_rc:
                    wrap_msg.pop("reasoning_content", None)
                messages.append(wrap_msg)
                for tc in wrap_msg.get("tool_calls") or []:
                    tc_id = str(tc.get("id") or "call_wrapup")
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "")
                    fn_args = _parse_tool_args(fn.get("arguments"))
                    toolkit.current_wake_num = wake_num
                    toolkit.current_turn_num = max_turns + 1
                    toolkit.wrapup_only = True
                    tool_out = toolkit.execute(fn_name, fn_args)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": tool_out,
                        }
                    )
                if toolkit.parked_this_wake:
                    stop_reason = "parked_grace"
                elif toolkit.posted_this_wake:
                    stop_reason = "posted_grace"
            except (QuotaExhaustedError, LLMTransportError) as exc:
                self.store.log_event(
                    self.campaign_id,
                    "wrapup_grace_error",
                    agent_name=agent_name,
                    detail={"wake": wake_num, "error": str(exc)[:300]},
                )

        # Preserve cross-wake prefix KV cache under Preserved Thinking (`clear_thinking: false` or explicit opt-out)
        preserved_mode = _uses_preserved_thinking(self.llm_config, active_client)
        strip_cfg = eff_cfg.get("strip_reasoning_on_wake_end", self.llm_config.get("strip_reasoning_on_wake_end", not preserved_mode))
        strip_on_end = bool(strip_cfg)
        if strip_on_end:
            keep_rc = int(eff_cfg.get("keep_reasoning_last_n", self.llm_config.get("keep_reasoning_last_n", 8)))
            messages = strip_old_reasoning(messages, keep_last_n=keep_rc)
        self.store.update_agent(
            self.campaign_id,
            agent_name,
            messages=messages,
            last_board_seq_read=live_seq_read,
            total_turns=int(agent["total_turns"]) + turns_executed,
        )
        return {
            "agent": agent_name,
            "wake": wake_num,
            "turns": turns_executed,
            "posted": toolkit.posted_this_wake,
            "parked": toolkit.parked_this_wake,
            "stop_reason": stop_reason,
        }
