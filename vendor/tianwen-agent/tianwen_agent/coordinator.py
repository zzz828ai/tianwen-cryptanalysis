"""Event-driven Tianwen-Agent Coordinator (Dynamic Lead Orchestration, 4-Layer Memory, Curriculum Ladder)."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import signal
import threading
import time
from typing import Any
import uuid

from .curriculum import (
    get_active_stage,
    get_curriculum_stages,
    is_curriculum_enabled,
    is_final_stage,
    stage_call_cap,
)
from .llm_client import OpenAIChatClient, build_model_clients, describe_available_models
from .memory import init_structured_memory
from .oracle import PinnedOracle
from .prompts import build_lead_system_prompt
from .specialist import SpecialistRunner
from .store import TianwenStore
from .web_tools import WebResearchClient


_MENTION_RE = re.compile(r"@([a-z0-9][a-z0-9_-]{1,31})", re.IGNORECASE)
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_worker_python(raw: str | None) -> str | None:
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute() and not p.is_file():
        cand = _REPO_ROOT / p
        if cand.is_file():
            return os.path.abspath(cand)
    return os.path.abspath(p) if p.is_file() else None


def _team_cfg(challenge: dict[str, Any]) -> dict[str, Any]:
    return dict(challenge.get("team") or {})


class TianwenCoordinator:
    """Zero-idle-cost event-driven coordinator orchestrating `@lead` and dynamic subagents."""

    def __init__(
        self,
        *,
        store: TianwenStore,
        llm_config: dict[str, Any],
        api_key: str | None = None,
    ) -> None:
        self.store = store
        self.llm_config = dict(llm_config)
        self.client = OpenAIChatClient(self.llm_config, api_key=api_key)
        self.model_clients = build_model_clients(self.llm_config, default_api_key=api_key)
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def create_campaign(
        self,
        *,
        challenge: dict[str, Any],
        workspace_root: Path,
        max_model_calls: int | None = None,
        max_tool_calls: int | None = None,
        parallel: int | None = None,
        guidance: str = "",
        campaign_id: str | None = None,
    ) -> str:
        team_cfg = _team_cfg(challenge)
        team_cfg.setdefault("orchestration", "lead")
        if parallel is not None:
            team_cfg["parallel"] = int(parallel)
        m_calls = int(max_model_calls if max_model_calls is not None else team_cfg.get("max_model_calls", 400))
        t_calls = int(max_tool_calls if max_tool_calls is not None else team_cfg.get("max_tool_calls", 1600))
        challenge_copy = json.loads(json.dumps(challenge))
        challenge_copy["team"] = team_cfg

        cid = campaign_id or f"tianwen_{int(time.time())}"
        if campaign_id is None and self.store.get_campaign(cid) is not None:
            cid = f"{cid}_{uuid.uuid4().hex[:4]}"
        ws_dir = (workspace_root / cid).resolve()
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "shared").mkdir(exist_ok=True)
        (ws_dir / "memory").mkdir(exist_ok=True)
        (ws_dir / "results").mkdir(exist_ok=True)
        (ws_dir / "lead").mkdir(exist_ok=True)

        (ws_dir / "shared" / "CHALLENGE.md").write_text(
            str(challenge_copy.get("specification_markdown") or ""),
            encoding="utf-8",
        )
        init_structured_memory(ws_dir, challenge_copy)

        cid = self.store.create_campaign(
            title=str(challenge_copy.get("title") or challenge_copy.get("challenge_id") or cid),
            challenge=challenge_copy,
            config=self.llm_config,
            workspace_dir=ws_dir,
            max_model_calls=m_calls,
            max_tool_calls=t_calls,
            campaign_id=cid,
        )

        lead_dir = "lead"
        lead_turns = int(team_cfg.get("lead_max_turns_per_wake", 18))
        lead_model = str(team_cfg.get("lead_model") or "").strip()
        avail_models = describe_available_models(self.llm_config)
        lead_prompt = build_lead_system_prompt(
            name="lead",
            owned_dir=lead_dir,
            max_turns_per_wake=lead_turns,
            challenge=challenge_copy,
            available_models=avail_models,
        )
        self.store.register_agent(
            cid,
            name="lead",
            role="lead",
            role_title="Principal Investigator & Orchestrator",
            isolation_mode="standard",
            model_alias=lead_model,
            owned_dir=lead_dir,
            max_turns_per_wake=lead_turns,
            system_prompt=lead_prompt,
        )

        stage0 = get_active_stage(challenge_copy, 0)
        stage_line = (
            f"\n- **Active Curriculum Stage 1**: `{stage0['id']}` — {stage0['label']} "
            f"(`oracle_parameters={stage0.get('oracle_parameters')}`)."
            if stage0 is not None
            else ""
        )
        kickoff_body = (
            f"@lead **CAMPAIGN LAUNCHED: {challenge_copy.get('title')}**\n\n"
            f"- **Target**: {challenge_copy.get('target_complexity')}"
            f"{stage_line}\n"
            f"- **Spec**: `shared/CHALLENGE.md` (already in your prompt).\n"
            f"- **Next Action**: Inspect the problem structure, compute profile, and model pool, spawn your initial "
            f"exploratory subagents + standalone `zero_import` verifier via `spawn_agent`, write `shared/plan.json`, "
            f"and call `wait_for_agents`."
        )
        if guidance.strip():
            kickoff_body += f"\n\n### Additional Operator Guidance\n{guidance.strip()}"
        post = self.store.post_board_message(
            cid,
            author="coordinator",
            mentions=["lead"],
            kind="update",
            body=kickoff_body,
        )
        self.store.enqueue_wake(
            cid,
            "lead",
            reason=f"Initial campaign launch — design & spawn initial research team (#{post['seq']})",
            triggered_by_seq=post["seq"],
            priority=1,
        )
        return cid

    def sync_compute_profile(self, campaign_id: str, compute_cfg: dict[str, Any]) -> None:
        """Update the persisted `challenge['compute']` block on an existing campaign cleanly (preserves KV cache)."""
        camp = self.store.get_campaign(campaign_id)
        if camp is None:
            raise ValueError(f"Campaign not found: {campaign_id}")
        updated = dict(camp["challenge"])
        updated["compute"] = dict(compute_cfg or {})
        self.store.update_campaign(campaign_id, challenge_json=json.dumps(updated, ensure_ascii=False))

    def post_user_message(self, campaign_id: str, text: str, *, author: str = "operator") -> dict[str, Any]:
        agents = self.store.list_agents(campaign_id)
        active_agents = [a for a in agents if a.get("state") != "killed"]
        active_names = [str(a["name"]) for a in active_agents]
        has_lead = "lead" in active_names
        inline = [m.lower() for m in _MENTION_RE.findall(text)]
        if "all" in inline:
            mentions = sorted(
                {
                    str(a["name"])
                    for a in active_agents
                    if str(a.get("isolation_mode") or "standard") != "clean_room"
                }
            )
        elif not inline:
            mentions = ["lead"] if has_lead else sorted(set(active_names))
        else:
            mentions = sorted({m for m in inline if m in active_names})
            if not mentions:
                mentions = ["lead"] if has_lead else sorted(set(active_names))

        post = self.store.post_board_message(
            campaign_id,
            author=author,
            mentions=mentions,
            kind="update",
            body=text,
        )
        for name in mentions:
            self.store.enqueue_wake(
                campaign_id,
                name,
                reason=f"Operator message #{post['seq']}",
                triggered_by_seq=post["seq"],
                priority=2,
            )
        return post

    def _build_oracle(self, challenge: dict[str, Any]) -> PinnedOracle | None:
        ocfg = challenge.get("oracle")
        if not isinstance(ocfg, dict) or not ocfg.get("script_path"):
            return None
        worker_py = _resolve_worker_python(_team_cfg(challenge).get("worker_python"))
        return PinnedOracle(ocfg, python_exe=worker_py)

    def _maybe_advance_curriculum_by_budget(
        self,
        campaign_id: str,
        camp: dict[str, Any],
        challenge: dict[str, Any],
        log_fn,
        elapsed: float,
    ) -> bool:
        """Auto-advance a warmup curriculum stage if its allocated budget cap is reached."""
        if not is_curriculum_enabled(challenge):
            return False
        stage_idx = int(camp.get("curriculum_stage_idx") or 0)
        if is_final_stage(challenge, stage_idx):
            return False
        stages = get_curriculum_stages(challenge)
        cur_stage = stages[stage_idx]
        cap = stage_call_cap(cur_stage, int(camp["max_model_calls"]))
        if cap is None:
            return False
        spent = max(0, int(camp["used_model_calls"]) - int(camp.get("curriculum_stage_start_calls") or 0))
        if spent < cap:
            return False

        next_idx = stage_idx + 1
        next_stage = stages[next_idx]
        self.store.update_campaign(
            campaign_id,
            curriculum_stage_idx=next_idx,
            curriculum_stage_start_calls=int(camp["used_model_calls"]),
        )
        live_agents = self.store.list_agents(campaign_id)
        active_names = [str(a["name"]) for a in live_agents if a.get("state") != "killed"]
        primary = ["lead"] if "lead" in active_names else active_names
        post = self.store.post_board_message(
            campaign_id,
            author="coordinator",
            mentions=primary,
            kind="update",
            body=(
                f"{' '.join('@' + n for n in primary)} **[CURRICULUM STAGE ADVANCE — Budget Cap Reached]**\n"
                f"Warmup stage `{cur_stage['id']}` reached its budget cap ({spent}/{cap} calls). "
                f"Advancing automatically to **`{next_stage['id']}` — {next_stage['label']}** "
                f"(`oracle_parameters={next_stage.get('oracle_parameters')}`) to protect final-target budget! "
                f"Distill any verified primitives into `memory/PRIMITIVES.md` and pivot active subagents cleanly to `{next_stage['id']}` "
                f"(do NOT split half the team chasing expired warmup stages)."
            ),
        )
        self.store.log_event(
            campaign_id,
            "curriculum_stage_advanced",
            detail={"from": cur_stage["id"], "to": next_stage["id"], "reason": "budget_cap", "spent": spent, "cap": cap},
        )
        for name in primary:
            self.store.enqueue_wake(
                campaign_id,
                name,
                reason=f"Curriculum advanced to {next_stage['id']} (#{post['seq']})",
                triggered_by_seq=post["seq"],
                priority=4,
            )
        log_fn(
            f"[+{int(elapsed):4d}s] CURRICULUM ADVANCE (budget cap {spent}/{cap}): "
            f"{cur_stage['id']} -> {next_stage['id']}"
        )
        return True

    def run_campaign(
        self,
        campaign_id: str,
        *,
        parallel: int | None = None,
        max_wall_seconds: int | None = None,
        install_signal_handlers: bool = True,
        log_fn=print,
    ) -> dict[str, Any]:
        camp = self.store.get_campaign(campaign_id)
        if camp is None:
            raise ValueError(f"Campaign not found: {campaign_id}")
        self.store.recover_after_crash(campaign_id)
        self.store.update_campaign(campaign_id, status="running", paused=0, stop_reason=None)

        challenge = camp["challenge"]
        team_cfg = _team_cfg(challenge)
        max_workers = max(1, int(parallel if parallel is not None else team_cfg.get("parallel", 4)))
        wall_limit = int(max_wall_seconds if max_wall_seconds is not None else team_cfg.get("max_wall_seconds", 10800))
        max_concurrent_solvers = int(team_cfg.get("max_concurrent_solvers", 14))
        enable_shell = bool(team_cfg.get("enable_shell", False))
        enable_web_search = bool(team_cfg.get("enable_web_search", False))
        worker_python = _resolve_worker_python(team_cfg.get("worker_python"))
        compute_cfg = challenge.get("compute") or {}
        workspace_dir = Path(camp["workspace_dir"])
        oracle = self._build_oracle(challenge)

        init_agents = self.store.list_agents(campaign_id)
        has_lead = any(a["role"] == "lead" for a in init_agents)

        shared_web_client: WebResearchClient | None = None
        if enable_web_search:
            zhipu_key = (os.environ.get("ZHIPU_API_KEY") or "").strip() or None
            if not zhipu_key and "bigmodel.cn" in self.client.endpoint.lower():
                try:
                    zhipu_key = self.client._resolve_api_key()
                except Exception:
                    zhipu_key = None
            if not zhipu_key:
                for mcli in self.model_clients.values():
                    if "bigmodel.cn" in mcli.endpoint.lower():
                        try:
                            zhipu_key = mcli._resolve_api_key()
                            if zhipu_key:
                                break
                        except Exception:
                            pass
            shared_web_client = WebResearchClient(zhipu_api_key=zhipu_key)

        runner = SpecialistRunner(
            store=self.store,
            client=self.client,
            model_clients=self.model_clients,
            campaign_id=campaign_id,
            workspace_dir=workspace_dir,
            oracle=oracle,
            worker_python=worker_python,
            llm_config=self.llm_config,
            max_concurrent_solvers=max_concurrent_solvers,
            enable_shell=enable_shell,
            enable_web_search=enable_web_search,
            web_client=shared_web_client,
            compute_cfg=compute_cfg,
            challenge=challenge,
        )

        # If resuming with empty queue and nothing solved, re-wake @lead (or any active subagents)
        if self.store.pending_wake_count(campaign_id) == 0 and int(camp["oracle_passed"]) == 0:
            latest = self.store.latest_board_seq(campaign_id)
            if has_lead:
                self.store.enqueue_wake(
                    campaign_id,
                    "lead",
                    reason=f"Campaign resumed at board #{latest}",
                    triggered_by_seq=latest,
                    priority=2,
                )
            else:
                for ag in init_agents:
                    if ag.get("state") != "killed":
                        self.store.enqueue_wake(
                            campaign_id,
                            str(ag["name"]),
                            reason=f"Campaign resumed at board #{latest}",
                            triggered_by_seq=latest,
                            priority=10,
                        )

        prev_sigint = None
        prev_sigterm = None
        if install_signal_handlers and threading.current_thread() is threading.main_thread():
            def _handle_sig(signum, _frame):
                log_fn(f"[tianwen] Received signal {signum}; pausing cleanly...")
                self._stop_event.set()
            prev_sigint = signal.signal(signal.SIGINT, _handle_sig)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sig)

        start_ts = time.monotonic()
        last_status_log = 0.0
        active_futures: dict[Future, tuple[int, str, str]] = {}
        victory_finalizing = False
        victory_lead_done = False
        last_completed_agent = ""
        lead_empty_waves = 0
        consecutive_zero_turn_net_errors = 0

        def _is_cancelled() -> bool:
            if self._stop_event.is_set():
                return True
            c = self.store.get_campaign(campaign_id)
            return bool(c and (c["paused"] or c["status"] == "stopped"))

        try:
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="tianwen") as pool:
                while True:
                    # 1. Reap finished futures
                    done_futs = [f for f in active_futures if f.done()]
                    for f in done_futs:
                        wid, aname, _wreason = active_futures.pop(f)
                        try:
                            res = f.result()
                            sreason = str(res.get("stop_reason", ""))
                            if sreason.startswith("quota_exhausted:"):
                                zero_turns = int(res.get("turns", 0)) == 0
                                self.store.requeue_claimed_wake(
                                    wid,
                                    campaign_id,
                                    aname,
                                    decrement_wake_count=zero_turns,
                                    activity="paused_quota",
                                    error=sreason,
                                )
                                self.store.update_campaign(
                                    campaign_id,
                                    paused=1,
                                    status="paused",
                                    stop_reason="quota_exhausted",
                                )
                                log_fn(
                                    f"[+{int(time.monotonic()-start_ts):4d}s] QUOTA EXHAUSTED on @{aname} — "
                                    f"freezing campaign & preserving wake queue ({sreason[:180]})"
                                )
                                continue
                            err = sreason if sreason.startswith("llm_error:") else ""
                            zero_turns = int(res.get("turns", 0)) == 0
                            is_net_err = bool(err) and ("Cancelled" not in err)
                            is_rate_limit_err = is_net_err and ("HTTP 429" in err)
                            if is_rate_limit_err:
                                self.store.requeue_claimed_wake(
                                    wid,
                                    campaign_id,
                                    aname,
                                    decrement_wake_count=zero_turns,
                                    activity="rate_limited_requeued",
                                    error=err,
                                )
                                log_fn(
                                    f"[+{int(time.monotonic()-start_ts):4d}s] wake RATE-LIMITED (429, requeued): @{aname} "
                                    f"turns={res['turns']} reason={sreason[:140]}"
                                )
                                continue
                            if is_net_err and zero_turns:
                                consecutive_zero_turn_net_errors += 1
                                self.store.requeue_claimed_wake(
                                    wid,
                                    campaign_id,
                                    aname,
                                    decrement_wake_count=True,
                                    activity="error",
                                    error=err,
                                )
                                log_fn(
                                    f"[+{int(time.monotonic()-start_ts):4d}s] wake NET-ERR (0 turns, requeued): @{aname} "
                                    f"streak={consecutive_zero_turn_net_errors} reason={sreason[:140]}"
                                )
                                if consecutive_zero_turn_net_errors >= 6:
                                    self.store.update_campaign(
                                        campaign_id,
                                        paused=1,
                                        status="paused",
                                        stop_reason="network_outage",
                                    )
                                    log_fn(
                                        f"[+{int(time.monotonic()-start_ts):4d}s] NETWORK OUTAGE ({consecutive_zero_turn_net_errors} consecutive 0-turn transport failures) — "
                                        f"freezing campaign & preserving wake queue!"
                                    )
                                continue
                            if not is_net_err:
                                consecutive_zero_turn_net_errors = 0
                            self.store.complete_wake(wid, campaign_id, aname, error=err)
                            last_completed_agent = aname
                            if aname != "lead":
                                lead_empty_waves = 0
                            elif victory_finalizing:
                                victory_lead_done = True
                            log_fn(
                                f"[+{int(time.monotonic()-start_ts):4d}s] wake done: @{aname} "
                                f"wake#{res['wake']} turns={res['turns']} posted={res['posted']} "
                                f"reason={sreason}"
                            )
                        except Exception as exc:
                            self.store.complete_wake(wid, campaign_id, aname, error=f"{type(exc).__name__}: {exc}")
                            log_fn(f"[+{int(time.monotonic()-start_ts):4d}s] wake ERROR @{aname}: {exc}")

                    camp = self.store.get_campaign(campaign_id)
                    assert camp is not None
                    elapsed = time.monotonic() - start_ts

                    # 2. Periodic status telemetry every 20s
                    if time.monotonic() - last_status_log >= 20.0:
                        last_status_log = time.monotonic()
                        pt = int(camp["total_prompt_tokens"])
                        ct = int(camp["total_cached_tokens"])
                        cache_pct = (100.0 * ct / pt) if pt > 0 else 0.0
                        running_names = [aname for (_, aname, _) in active_futures.values()]
                        st_obj = get_active_stage(challenge, int(camp.get("curriculum_stage_idx") or 0))
                        st_tag = f" stage={st_obj['id']}" if st_obj else ""
                        log_fn(
                            f"[+{int(elapsed):4d}s] {campaign_id}{st_tag} calls={camp['used_model_calls']}/{camp['max_model_calls']} "
                            f"tools={camp['used_tool_calls']}/{camp['max_tool_calls']} "
                            f"board=#{self.store.latest_board_seq(campaign_id)} "
                            f"kv_cache={cache_pct:.1f}% oracle_ok={camp['oracle_passed']} "
                            f"active={running_names} pending={self.store.pending_wake_count(campaign_id)}"
                        )

                    # 3. Check stop / pause / budget / wall-time conditions
                    if self._stop_event.is_set() or camp["paused"] or camp["status"] == "stopped":
                        if not active_futures:
                            if camp["status"] not in ("stopped", "solved"):
                                preserved_reason = (
                                    camp.get("stop_reason")
                                    if camp.get("stop_reason") in ("quota_exhausted", "network_outage")
                                    else "paused_by_operator"
                                )
                                self.store.update_campaign(campaign_id, status="paused", stop_reason=preserved_reason)
                            break
                        time.sleep(0.5)
                        continue

                    if int(camp["used_model_calls"]) >= int(camp["max_model_calls"]):
                        if not active_futures:
                            self.store.update_campaign(campaign_id, status="budget_exhausted", stop_reason="max_model_calls")
                            break
                        time.sleep(0.5)
                        continue

                    if int(camp["used_tool_calls"]) >= int(camp["max_tool_calls"]):
                        if not active_futures:
                            self.store.update_campaign(campaign_id, status="budget_exhausted", stop_reason="max_tool_calls")
                            break
                        time.sleep(0.5)
                        continue

                    if elapsed >= wall_limit:
                        if not active_futures:
                            self.store.update_campaign(campaign_id, status="stopped", stop_reason="max_wall_seconds")
                            break
                        time.sleep(0.5)
                        continue

                    # 4. Oracle Victory check (FINAL target stage)
                    if int(camp["oracle_passed"]) > 0:
                        victory_finalizing = True
                        if not active_futures and self.store.pending_wake_count(campaign_id) == 0:
                            if has_lead and not victory_lead_done and last_completed_agent != "lead":
                                victory_lead_done = True
                                latest_v = self.store.latest_board_seq(campaign_id)
                                self.store.enqueue_wake(
                                    campaign_id,
                                    "lead",
                                    reason=f"Final target certified by verify_oracle (#{latest_v}) — finalize verification & close out",
                                    triggered_by_seq=latest_v,
                                    priority=1,
                                )
                            else:
                                self.store.update_campaign(campaign_id, status="solved", stop_reason="oracle_certified_ok")
                                log_fn(f"[+{int(elapsed):4d}s] CAMPAIGN SOLVED — ORACLE CERTIFIED OK!")
                                break

                    # 4b. Curriculum warmup stage budget-cap auto-advance
                    if not victory_finalizing:
                        self._maybe_advance_curriculum_by_budget(
                            campaign_id, camp, challenge, log_fn, elapsed
                        )

                    # 5. Reactive Lead-Orchestrator Wave Wakeup
                    all_idle = (not active_futures) and (self.store.pending_wake_count(campaign_id) == 0)
                    if has_lead and not victory_finalizing and all_idle:
                        latest_seq = self.store.latest_board_seq(campaign_id)
                        if last_completed_agent != "lead":
                            lead_empty_waves = 0
                            self.store.enqueue_wake(
                                campaign_id,
                                "lead",
                                reason=(
                                    f"Subagent wave completed at board #{latest_seq} — review findings & workspace artifacts, "
                                    f"update memory/ if needed, kill falsified tracks, and reuse (`send_to_agent`) or "
                                    f"spawn (`spawn_agent`) subagents for the next sprint."
                                ),
                                triggered_by_seq=latest_seq,
                                priority=2,
                            )
                        else:
                            lead_empty_waves += 1
                            used_c = int(camp["used_model_calls"])
                            max_c = max(1, int(camp["max_model_calls"]))
                            rem_c = max(0, max_c - used_c)
                            min_halt_share = float(team_cfg.get("lead_min_budget_share_before_halt", 0.85))
                            allow_early_halt = bool(team_cfg.get("lead_allow_early_halt", max_c <= 60))
                            max_empty = (
                                max(1, int(team_cfg.get("lead_max_empty_wakes", 2)))
                                if (allow_early_halt or used_c >= int(max_c * min_halt_share))
                                else max(3, int(team_cfg.get("lead_max_paradigm_resets", 4)))
                            )
                            if lead_empty_waves < max_empty and rem_c > 0:
                                self.store.enqueue_wake(
                                    campaign_id,
                                    "lead",
                                    reason=(
                                        f"PREMATURE HALT BLOCKED ({rem_c}/{max_c} model calls remaining, oracle_passed == 0, board #{latest_seq}): "
                                        f"Published literature bounds or negative results on one attack family (e.g. a restricted structural ansatz or black-box solver) "
                                        f"ONLY rule out those specific modeling assumptions—NEVER conclude the target is unreachable while budget remains! "
                                        f"1) Record the falsified family concisely in `memory/GRAVEYARD.md` (keeping active-route details OUT of `memory/PRIMITIVES.md`), "
                                        f"2) update `memory/ASSUMPTIONS.md` with unspoken modeling choices shared by all prior tracks, "
                                        f"3) `spawn_agent` a multi-pronged orthogonal wave (3–6 subagents in parallel exploring genuinely DIFFERENT mathematical representations, "
                                        f"including at least one `isolation='clean_room'` explorer with a target-only `brief` and a `zero_import` verifier if none is active), "
                                        f"and 4) refresh `shared/plan.json` before `wait_for_agents`."
                                    ),
                                    triggered_by_seq=latest_seq,
                                    priority=2,
                                )
                            else:
                                self.store.update_campaign(
                                    campaign_id,
                                    status="idle_converged",
                                    stop_reason="lead_halted_all_idle",
                                )
                                break
                    elif (not has_lead) and (not victory_finalizing) and all_idle:
                        self.store.update_campaign(
                            campaign_id,
                            status="idle_converged",
                            stop_reason="all_subagents_idle",
                        )
                        break

                    # 6. Dispatch pending wakes up to max_workers
                    dispatched = 0
                    while len(active_futures) < max_workers:
                        wake = self.store.claim_next_wake(campaign_id)
                        if wake is None:
                            break
                        wid = int(wake["id"])
                        aname = str(wake["agent_name"])
                        reason = str(wake["reason"])
                        eff_pri = wake.get("effective_priority")
                        base_pri = wake.get("priority")
                        pri_tag = ""
                        if eff_pri is not None and base_pri is not None and abs(float(eff_pri) - float(base_pri)) >= 0.05:
                            pri_tag = f" [pri={float(eff_pri):.1f}<-{int(base_pri)}]"
                        log_fn(f"[+{int(elapsed):4d}s] wake start: @{aname}{pri_tag} <- {reason[:120]}")
                        fut = pool.submit(
                            runner.run_wake,
                            agent_name=aname,
                            wake_reason=reason,
                            cancelled=_is_cancelled,
                        )
                        active_futures[fut] = (wid, aname, reason)
                        dispatched += 1

                    if dispatched == 0:
                        time.sleep(0.35)
        finally:
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)

        return self.store.get_campaign(campaign_id) or {}
