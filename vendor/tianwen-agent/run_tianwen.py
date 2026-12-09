#!/usr/bin/env python3
"""Unified CLI for Tianwen-Agent (天问): --preflight, --start, --resume, --status, --post, --serve."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from tianwen_agent.coordinator import TianwenCoordinator
from tianwen_agent.llm_client import OpenAIChatClient, build_model_clients, resolve_proxy_for_endpoint
from tianwen_agent.oracle import PinnedOracle
from tianwen_agent.store import TianwenStore
from tianwen_agent.web_ui import make_http_server


ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT_DIR / "configs" / "models" / "glm.json"
DEFAULT_CHALLENGE = ROOT_DIR / "configs" / "challenges" / "toy_spn_key_recovery.json"
DEFAULT_DATA_DIR = ROOT_DIR / "data"


def _resolve_worker_python(raw: str | None) -> str:
    if raw:
        p = Path(raw).expanduser()
        if not p.is_absolute() and not p.is_file():
            cand = ROOT_DIR / p
            if cand.is_file():
                return os.path.abspath(cand)
        if p.is_file():
            return os.path.abspath(p)
    return sys.executable


def _load_json(path: str | Path) -> dict:
    # [local patch] utf-8-sig so a BOM written by a Windows editor or PowerShell
    # does not abort startup with "Unexpected UTF-8 BOM". Plain UTF-8 decodes the same.
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _resolve_api_key(llm_cfg: dict) -> str:
    try:
        return OpenAIChatClient(llm_cfg)._resolve_api_key()
    except Exception:
        return ""


def cmd_preflight(llm_cfg: dict, challenge: dict) -> int:
    print("=== Tianwen-Agent Preflight Check ===")
    all_ok = True

    # 1. Toolchain check (C++ compiler + worker python with numpy/scipy/z3/pysat)
    cxx = shutil.which("clang++") or shutil.which("g++")
    team_cfg = challenge.get("team") or {}
    wpy = _resolve_worker_python(team_cfg.get("worker_python"))
    py_ok = False
    if Path(wpy).is_file():
        proc = subprocess.run(
            [wpy, "-c", "import numpy, scipy, z3, pysat; print('OK')"],
            capture_output=True,
            text=True,
        )
        py_ok = proc.returncode == 0 and "OK" in proc.stdout
    print(f"[1/4] Toolchain: cxx={cxx or 'MISSING (optional)'} | worker_python={wpy} (numpy/scipy/z3/pysat={'OK' if py_ok else 'MISSING'})")
    # [local patch] A missing C++ compiler only blocks compile-heavy targets (bitsliced
    # AES, wide Keccak); every default campaign runs without one. Treating it as fatal
    # made preflight permanently FAILED on a stock Windows box, contradicting `doctor`,
    # which classifies the same check as optional. Only the scientific stack is required.
    if not py_ok:
        all_ok = False

    # 2. Pinned Oracle SHA-256 + generic reject self-test
    try:
        oracle = PinnedOracle(challenge["oracle"], python_exe=wpy)
        bad_res = oracle.evaluate({})
        ok_oracle = (bad_res.get("passed") is False) and bool(bad_res.get("mismatches"))
        print(f"[2/4] Pinned Oracle: SHA-256 verified ({oracle.expected_sha256[:12]}...), reject test={'OK' if ok_oracle else 'FAIL'} ({bad_res.get('elapsed_sec')}s)")
        if not ok_oracle:
            all_ok = False
    except Exception as exc:
        print(f"[2/4] Pinned Oracle: FAIL ({exc})")
        all_ok = False

    # 3. Proxy & API key presence (never print key!)
    u_proxy = llm_cfg.get("use_proxy")
    proxy = resolve_proxy_for_endpoint(llm_cfg["endpoint"], use_proxy=bool(u_proxy) if u_proxy is not None else None)
    api_key = _resolve_api_key(llm_cfg)
    print(f"[3/4] Transport: endpoint={llm_cfg['endpoint']} | http2={llm_cfg.get('http2')} | proxy={proxy or 'direct'} | api_key={'SET' if api_key else 'MISSING'}")
    if not api_key:
        all_ok = False
        return 1

    # 4. Live streaming + tool_stream probe on default model AND any pooled models
    probe_tools = [
        {
            "type": "function",
            "function": {
                "name": "ping",
                "description": "Echo a confirmation word.",
                "parameters": {"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]},
            },
        }
    ]
    probe_targets: list[tuple[str, OpenAIChatClient, str]] = [
        ("default", OpenAIChatClient(llm_cfg, api_key=api_key), "low")
    ]
    seen_models = {(llm_cfg.get("endpoint"), llm_cfg.get("api_model"))}
    model_clients = build_model_clients(llm_cfg, default_api_key=api_key)
    for mname, mclient in model_clients.items():
        key_pair = (mclient.endpoint, mclient.model)
        if key_pair not in seen_models:
            seen_models.add(key_pair)
            mspec = (llm_cfg.get("models") or {}).get(mname) or {}
            eff = str(mspec.get("reasoning_effort") or "low")
            probe_targets.append((f"model:{mname}", mclient, eff))

    for label, client, eff in probe_targets:
        try:
            t0 = time.monotonic()
            tc_mode = str(client.config.get("turn0_tool_choice") or "auto")
            resp = client.chat(
                messages=[
                    {"role": "system", "content": "Call the `ping` tool with msg='tianwen_ok'."},
                    {"role": "user", "content": "Run preflight ping now."},
                ],
                tools=probe_tools,
                reasoning_effort=eff,
                tool_choice=tc_mode,
            )
            tcs = resp.message.get("tool_calls") or []
            tc_ok = len(tcs) >= 1 and (tcs[0].get("function") or {}).get("name") == "ping"
            print(
                f"[4/4] Live Stream+Tools ({label}, {client.model}, effort={eff}, tc={tc_mode}, max_tokens={client.config.get('per_call_max_tokens')}): "
                f"{'OK' if tc_ok else 'PARTIAL'} | "
                f"served={resp.model} | http={resp.http_version} | elapsed={time.monotonic()-t0:.2f}s | "
                f"tokens(prompt={resp.prompt_tokens}, cached={resp.cached_tokens}, out={resp.completion_tokens}) | "
                f"tool_calls={len(tcs)}"
            )
            if not tc_ok:
                all_ok = False
        except Exception as exc:
            print(f"[4/4] Live Stream+Tools ({label}, {client.model}, effort={eff}): FAIL ({exc})")
            all_ok = False

    print(f"=== Preflight Result: {'ALL 4/4 PASSED' if all_ok else 'FAILED'} ===")
    return 0 if all_ok else 1


def cmd_status(store: TianwenStore, campaign_id: str | None) -> int:
    if not campaign_id:
        camps = store.list_campaigns()
        if not camps:
            print("No Tianwen-Agent campaigns found.")
            return 0
        for c in camps:
            pt, ct = int(c["total_prompt_tokens"]), int(c["total_cached_tokens"])
            kv = f"{100.0 * ct / pt:.1f}%" if pt else "0.0%"
            print(
                f"{c['id']} | {c['status']:16s} | calls={c['used_model_calls']:3d}/{c['max_model_calls']:3d} | "
                f"tools={c['used_tool_calls']:4d}/{c['max_tool_calls']:4d} | kv={kv:5s} | oracle_ok={c['oracle_passed']} | {c['title']}"
            )
        return 0

    c = store.get_campaign(campaign_id)
    if c is None:
        print(f"Campaign not found: {campaign_id}")
        return 1
    pt, ct = int(c["total_prompt_tokens"]), int(c["total_cached_tokens"])
    kv = f"{100.0 * ct / pt:.1f}%" if pt else "0.0%"
    print(f"=== {c['id']} — {c['title']} ===")
    print(f"Status: {c['status']} (paused={bool(c['paused'])}, stop_reason={c['stop_reason']})")
    print(f"Budget: model_calls={c['used_model_calls']}/{c['max_model_calls']} | tool_calls={c['used_tool_calls']}/{c['max_tool_calls']} | kv_cache={kv} | oracle_ok={c['oracle_passed']}")
    print(f"Workspace: {c['workspace_dir']}")
    print("\nSpecialists:")
    for a in store.list_agents(campaign_id):
        akv = f"{100.0 * a['cached_tokens'] / a['prompt_tokens']:.0f}%" if a["prompt_tokens"] else "—"
        iso = a.get("isolation_mode") or "standard"
        mdl = a.get("model_alias") or "default"
        print(
            f"  @{a['name']:15s} | {a['state']:7s} | iso={iso:11s} | mdl={mdl:14s} | "
            f"wakes={a['wake_count']:2d} | calls={a['total_llm_calls']:3d} | tools={a['total_tool_calls']:3d} | kv={akv:4s} | {a['current_activity']}"
        )
    print("\nRecent Board Posts:")
    for m in store.get_board_messages(campaign_id, since_seq=0, limit=100)[-8:]:
        prev = m["body"].replace("\n", " ")[:120]
        print(f"  #{m['seq']:2d} [@{m['author']:13s}] ({m['kind']}) {prev}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Tianwen-Agent (天问) General-Purpose Dynamic Multi-Agent Cryptanalysis CLI")
    parser.add_argument("--data-dir", type=str, default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--config", type=str, default=str(DEFAULT_CONFIG))
    parser.add_argument("--challenge", type=str, default=str(DEFAULT_CHALLENGE))
    parser.add_argument("--preflight", action="store_true", help="Run 4-stage live preflight check")
    parser.add_argument("--start", action="store_true", help="Create and run a new campaign")
    parser.add_argument("--resume", type=str, default="", help="Resume an existing campaign ID")
    parser.add_argument("--status", nargs="?", const="__ALL__", default=None, help="Show campaign status")
    parser.add_argument("--post", type=str, default="", help="Post operator message to campaign ID")
    parser.add_argument("--message", type=str, default="", help="Message body for --post")
    parser.add_argument("--serve", action="store_true", help="Run the real-time Tianwen Web Console")
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8798)
    parser.add_argument("--max-calls", type=int, default=None)
    parser.add_argument("--max-tools", type=int, default=None)
    parser.add_argument("--add-calls", type=int, default=0)
    parser.add_argument("--add-tools", type=int, default=0)
    parser.add_argument("--parallel", type=int, default=None)
    parser.add_argument("--allow-shell", action="store_true", help="Explicitly opt in to local run_shell command execution for this run")
    parser.add_argument("--enable-web", action="store_true", help="Explicitly opt in to web_search/web_fetch for this run")
    parser.add_argument("--sync-compute", action="store_true", help="Sync updated compute profile (local RSS guard + remote nodes) from --challenge when resuming")
    parser.add_argument("--guidance", type=str, default="")
    args = parser.parse_args()

    llm_cfg = _load_json(args.config)
    challenge = _load_json(args.challenge)
    if args.allow_shell or args.enable_web:
        tsec = dict(challenge.get("team") or {})
        if args.allow_shell:
            tsec["enable_shell"] = True
        if args.enable_web:
            tsec["enable_web_search"] = True
        challenge["team"] = tsec
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "tianwen.sqlite3"
    ws_root = data_dir / "campaigns"

    if args.preflight:
        return cmd_preflight(llm_cfg, challenge)

    store = TianwenStore(db_path)
    try:
        if args.status is not None:
            return cmd_status(store, None if args.status == "__ALL__" else args.status)

        if args.serve:
            coord = TianwenCoordinator(store=store, llm_config=llm_cfg, api_key=_resolve_api_key(llm_cfg) or None)
            srv = make_http_server(store=store, coordinator=coord, host=args.host, port=args.port)
            print(f"Tianwen-Agent Web Console listening on http://{args.host}:{args.port}/ (db={db_path})", flush=True)
            srv.serve_forever()
            return 0

        if args.post:
            if not args.message.strip():
                print("--message is required with --post")
                return 1
            coord = TianwenCoordinator(store=store, llm_config=llm_cfg, api_key="")
            post = coord.post_user_message(args.post, args.message)
            print(f"Posted #{post['seq']} to {args.post} -> waking {post['mentions']}")
            return 0

        api_key = _resolve_api_key(llm_cfg)
        if not api_key and not llm_cfg.get("allow_empty_key"):
            print(f"Missing API key (set {llm_cfg.get('api_key_env', 'ZHIPU_API_KEY')})")
            return 1

        coord = TianwenCoordinator(store=store, llm_config=llm_cfg, api_key=api_key)

        if args.start:
            cid = coord.create_campaign(
                challenge=challenge,
                workspace_root=ws_root,
                max_model_calls=args.max_calls,
                max_tool_calls=args.max_tools,
                parallel=args.parallel,
                guidance=args.guidance,
            )
            print(f"Created campaign {cid} in {ws_root / cid}", flush=True)
            final = coord.run_campaign(cid, parallel=args.parallel)
            print(f"Finished {cid}: status={final.get('status')} stop_reason={final.get('stop_reason')} oracle_passed={final.get('oracle_passed')}", flush=True)
            return 0

        if args.resume:
            cid = args.resume
            if args.add_calls > 0 or args.add_tools > 0:
                store.add_budget(cid, add_model_calls=args.add_calls, add_tool_calls=args.add_tools)
            if args.sync_compute and challenge.get("compute"):
                coord.sync_compute_profile(cid, challenge["compute"])
                print(f"Synced compute profile into {cid}: remote_nodes={[n.get('name') for n in (challenge['compute'].get('remote_nodes') or [])]}", flush=True)
            if args.guidance.strip():
                coord.post_user_message(cid, args.guidance.strip())
            print(f"Resuming campaign {cid}...", flush=True)
            final = coord.run_campaign(cid, parallel=args.parallel)
            print(f"Finished {cid}: status={final.get('status')} stop_reason={final.get('stop_reason')} oracle_passed={final.get('oracle_passed')}", flush=True)
            return 0

        parser.print_help()
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
