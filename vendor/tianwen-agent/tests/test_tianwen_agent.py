"""Comprehensive unit and end-to-end integration tests for Tianwen-Agent."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tianwen_agent.compute import (
    RemoteComputeExecutor,
    RemoteNodeSpec,
    format_compute_prompt_section,
    parse_remote_nodes,
    run_local_with_rss_guard,
)
from tianwen_agent.coordinator import TianwenCoordinator
from tianwen_agent.llm_client import (
    LLMResponse,
    LLMTransportError,
    OpenAIChatClient,
    build_model_clients,
    describe_available_models,
    is_quota_exhausted_response,
    normalize_reasoning_effort,
    resolve_proxy_for_endpoint,
)
from tianwen_agent.memory import (
    check_memory_write_budget,
    collect_memory_injection,
    format_memory_budget_status,
    init_structured_memory,
    memory_file_budget_meta,
    parse_memory_hashes,
)
from tianwen_agent.oracle import PinnedOracle, sha256_file
from tianwen_agent.prompts import build_dynamic_subagent_prompt, build_lead_system_prompt
from tianwen_agent.skills import discover_skills, load_skill_text
from tianwen_agent.specialist import (
    SpecialistRunner,
    microcompact_old_tool_outputs,
    safe_compact_messages,
    strip_old_reasoning,
)
from tianwen_agent.store import TianwenStore
from tianwen_agent.tools import SpecialistToolkit, is_detached_bg_command
from tianwen_agent.web_tools import (
    WebResearchClient,
    _unwrap_mcp_payload,
    compact_search_query,
    is_safe_public_url,
    relax_academic_query,
)
from tianwen_agent.web_ui import make_http_server


ROOT = Path(__file__).resolve().parent.parent
LWE_DEMO_CFG = json.loads((ROOT / "configs" / "challenges" / "toy_lwe_secret_recovery.json").read_text(encoding="utf-8"))
SPN_DEMO_CFG = json.loads((ROOT / "configs" / "challenges" / "toy_spn_key_recovery.json").read_text(encoding="utf-8"))
ARX_DEMO_CFG = json.loads((ROOT / "configs" / "challenges" / "toy_arx_collision.json").read_text(encoding="utf-8"))

TEST_VALID_LWE_WITNESS = {
    "secret": [14, 52, 83, 7, 61, 29],
}


def _sse_chunks_for_reply(
    *,
    content: str = "",
    reasoning: str = "",
    tool_calls: list[dict] | None = None,
    finish_reason: str = "stop",
    prompt_tokens: int = 100,
    cached_tokens: int = 60,
    completion_tokens: int = 25,
) -> bytes:
    lines: list[str] = []
    if reasoning:
        lines.append(
            "data: "
            + json.dumps(
                {
                    "model": "mock-flagship",
                    "choices": [{"index": 0, "delta": {"reasoning_content": reasoning}, "finish_reason": None}],
                }
            )
        )
    if content:
        lines.append(
            "data: "
            + json.dumps(
                {
                    "model": "mock-flagship",
                    "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
                }
            )
        )
    if tool_calls:
        for idx, tc in enumerate(tool_calls):
            arg_str = tc["arguments"] if isinstance(tc["arguments"], str) else json.dumps(tc["arguments"])
            mid = max(1, len(arg_str) // 2)
            lines.append(
                "data: "
                + json.dumps(
                    {
                        "model": "mock-flagship",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": {"name": tc["name"], "arguments": arg_str[:mid]},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
            lines.append(
                "data: "
                + json.dumps(
                    {
                        "model": "mock-flagship",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "function": {"arguments": arg_str[mid:]},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
    lines.append(
        "data: "
        + json.dumps(
            {
                "model": "mock-flagship",
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "prompt_tokens_details": {"cached_tokens": cached_tokens},
                    "completion_tokens_details": {"reasoning_tokens": 10},
                },
            }
        )
    )
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode("utf-8")


class TestPinnedOracleAndConfigs(unittest.TestCase):
    def test_oracle_sha256_multi_family_vectors_and_lead_configs(self) -> None:
        glm_config = json.loads((ROOT / "configs" / "models" / "glm.json").read_text(encoding="utf-8"))
        self.assertEqual(glm_config["api_model"], "glm-5")
        self.assertEqual(glm_config["api_key_env"], "ZHIPU_API_KEY")
        self.assertNotIn("api_key", glm_config)
        self.assertNotIn("api_key_file", glm_config)
        model_aliases = {model["alias"] for model in describe_available_models(glm_config)}

        # Every shipped synthetic challenge uses pure Dynamic Lead Orchestration and safe-by-default permissions
        for cfg in (SPN_DEMO_CFG, ARX_DEMO_CFG, LWE_DEMO_CFG):
            self.assertIn("team", cfg)
            self.assertNotIn("swarm", cfg)
            self.assertEqual(cfg["team"].get("orchestration"), "lead")
            self.assertNotIn("roster", cfg["team"])
            self.assertFalse(cfg["team"].get("enable_shell", True))
            self.assertFalse(cfg["team"].get("enable_web_search", True))
            self.assertEqual(cfg["compute"]["remote_nodes"], [])
            if lead_model := cfg["team"].get("lead_model"):
                self.assertIn(lead_model, model_aliases)

        # 1. Lattice / LWE family
        oracle_lwe = PinnedOracle(LWE_DEMO_CFG["oracle"])
        ok_lwe = oracle_lwe.evaluate(TEST_VALID_LWE_WITNESS)
        self.assertTrue(ok_lwe["passed"], ok_lwe)
        self.assertEqual(ok_lwe["family"], "toy_lwe_secret")
        bad_lwe = oracle_lwe.evaluate({"secret": [0, 0, 0, 0, 0, 0]})
        self.assertFalse(bad_lwe["passed"])
        self.assertIn("lwe_error_bound_exceeded", bad_lwe["mismatches"])

        # 2. Block-Cipher / SPN family (2r warmup & 3r target)
        oracle_spn = PinnedOracle(SPN_DEMO_CFG["oracle"])
        ok_spn3 = oracle_spn.evaluate({"key_hex": "a73d"})
        self.assertTrue(ok_spn3["passed"], ok_spn3)
        ok_spn2 = oracle_spn.evaluate({"key_hex": "5a3c"}, parameters_override={"rounds": 2})
        self.assertTrue(ok_spn2["passed"], ok_spn2)
        bad_spn = oracle_spn.evaluate({"key_hex": "0000"})
        self.assertFalse(bad_spn["passed"])
        self.assertIn("known_plaintext_mismatch", bad_spn["mismatches"])

        # 3. Hash / ARX Compression family
        oracle_arx = PinnedOracle(ARX_DEMO_CFG["oracle"])
        same_arx = oracle_arx.evaluate({"m1_hex": "00000001", "m2_hex": "00000001"})
        self.assertFalse(same_arx["passed"])
        self.assertIn("distinct_messages_required", same_arx["mismatches"])


class TestLLMClientAndModelPool(unittest.TestCase):
    def test_normalization_proxy_bypass_and_eof_salvage(self) -> None:
        import httpx

        self.assertEqual(normalize_reasoning_effort("medium"), "high")
        self.assertEqual(normalize_reasoning_effort("max"), "max")
        self.assertEqual(normalize_reasoning_effort("low"), "low")
        self.assertIsNone(resolve_proxy_for_endpoint("http://127.0.0.1:9999/v1/chat/completions"))
        self.assertIsNone(resolve_proxy_for_endpoint("https://api.deepseek.com/v1/chat/completions"))
        self.assertIsNone(resolve_proxy_for_endpoint("https://open.bigmodel.cn/api/paas/v4/chat/completions"))
        self.assertIsNone(resolve_proxy_for_endpoint("https://api.openai.com/v1/chat/completions", use_proxy=False))

        def _eof_drop_iter():
            yield 'data: {"model":"deepseek-flash","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"tc1","type":"function","function":{"name":"list_agents","arguments":"{}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":50,"completion_tokens":12}}'
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

        msg, fin, mdl, usg = OpenAIChatClient._read_sse_lines(
            _eof_drop_iter(),
            call_deadline=9e12,
            cancelled=lambda: False,
            fallback_model="fallback",
        )
        self.assertEqual(fin, "tool_calls")
        self.assertEqual(mdl, "deepseek-flash")
        self.assertEqual(msg["tool_calls"][0]["function"]["name"], "list_agents")
        self.assertEqual(usg["prompt_tokens"], 50)

    def test_sse_tool_stream_429_refund_and_502_uncertain_retry(self) -> None:
        state = {"count": 0, "seen_payloads": []}

        class MockHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                state["seen_payloads"].append(body)
                state["count"] += 1
                c = state["count"]
                if c == 1:
                    self.send_response(429)
                    self.end_headers()
                    self.wfile.write(b'{"error":"rate_limit"}')
                    return
                if c == 2:
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(b"Bad Gateway")
                    return
                payload = _sse_chunks_for_reply(
                    reasoning="thinking deeply",
                    tool_calls=[{"id": "tc_1", "name": "ping", "arguments": {"x": 42}}],
                    finish_reason="tool_calls",
                    prompt_tokens=200,
                    cached_tokens=150,
                    completion_tokens=30,
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            cfg = {
                "endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
                "api_model": "glm-5.4",
                "allow_empty_key": True,
                "http2": False,
                "stream": True,
                "tool_stream": True,
                "retry_limit": 2,
                "in_turn_transport_retry_limit": 2,
                "thinking": {"type": "enabled", "clear_thinking": False},
            }
            client = OpenAIChatClient(cfg, api_key="")
            ledger = {"reserved": 0, "refunded": 0, "statuses": []}

            resp = client.chat(
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}],
                reasoning_effort="medium",
                reserve_call=lambda: (ledger.__setitem__("reserved", ledger["reserved"] + 1) or True),
                refund_call=lambda: ledger.__setitem__("refunded", ledger["refunded"] + 1),
                on_attempt_result=lambda r: ledger["statuses"].append(r["status"]),
            )
            self.assertEqual(resp.finish_reason, "tool_calls")
            self.assertEqual(resp.cached_tokens, 150)
            self.assertEqual(resp.message["reasoning_content"], "thinking deeply")
            self.assertEqual(resp.message["tool_calls"][0]["function"]["name"], "ping")
            self.assertEqual(ledger["reserved"], 3)
            self.assertEqual(ledger["refunded"], 1)
            self.assertEqual(ledger["statuses"], ["rejected", "uncertain", "ok"])
            self.assertTrue(state["seen_payloads"][0]["tool_stream"])
            self.assertEqual(state["seen_payloads"][0]["reasoning_effort"], "high")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_endpoint_concurrency_gate_prevents_429_burst(self) -> None:
        lock = threading.Lock()
        state = {"in_flight": 0, "max_seen": 0, "rejected_429": 0}

        class ConcurrencyLimitedHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(n)
                with lock:
                    state["in_flight"] += 1
                    cur = state["in_flight"]
                    state["max_seen"] = max(state["max_seen"], cur)
                try:
                    if cur > 2:
                        with lock:
                            state["rejected_429"] += 1
                        self.send_response(429)
                        self.end_headers()
                        self.wfile.write(b'{"error":{"code":"1302","message":"rate limit"}}')
                        return
                    time.sleep(0.10)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    body = json.dumps(
                        {
                            "model": "mock-model",
                            "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                        }
                    )
                    self.wfile.write(body.encode("utf-8"))
                finally:
                    with lock:
                        state["in_flight"] -= 1

        srv = ThreadingHTTPServer(("127.0.0.1", 0), ConcurrencyLimitedHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            cfg = {
                "endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
                "api_model": "mock-model",
                "allow_empty_key": True,
                "stream": False,
                "max_in_flight_requests": 2,
                "min_request_interval_seconds": 0.02,
                "retry_limit": 0,
            }
            clients = [OpenAIChatClient(cfg, api_key="") for _ in range(6)]
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(c.chat, messages=[{"role": "user", "content": "hi"}]) for c in clients]
                res = [f.result() for f in futs]
            self.assertEqual(len(res), 6)
            self.assertEqual(state["rejected_429"], 0)
            self.assertLessEqual(state["max_seen"], 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_stream_max_bytes_multiprovider_usage_and_model_pool(self) -> None:
        sig = inspect.signature(OpenAIChatClient._read_sse_lines)
        self.assertEqual(sig.parameters["max_bytes"].default, 128_000_000)

        chunk = json.dumps({"choices": [{"delta": {"reasoning_content": "x" * 200}}]})
        with self.assertRaises(LLMTransportError) as cm:
            OpenAIChatClient._read_sse_lines(
                [f"data: {chunk}\n", f"data: {chunk}\n", "data: [DONE]\n"],
                call_deadline=time.time() + 30,
                cancelled=lambda: False,
                fallback_model="test-m",
                max_bytes=120,
            )
        self.assertIn("max_bytes", str(cm.exception))

        pt, ct, cpt, rt = OpenAIChatClient._extract_usage(
            {"prompt_tokens": 500, "prompt_cache_hit_tokens": 384, "completion_tokens": 40, "completion_tokens_details": {"reasoning_tokens": 25}}
        )
        self.assertEqual((pt, ct, cpt, rt), (500, 384, 40, 25))
        self.assertTrue(is_quota_exhausted_response(429, '{"error":{"code":"1310","message":"您已达到每周/每月使用上限"}}'))
        self.assertTrue(is_quota_exhausted_response(402, '{"error":{"message":"Insufficient Balance"}}'))
        self.assertFalse(is_quota_exhausted_response(429, '{"error":{"code":"1302","message":"rate limit"}}'))

        seen_payloads: list[dict] = []

        class CompatHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                seen_payloads.append(json.loads(self.rfile.read(n).decode("utf-8")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                c1 = {
                    "model": "deepseek-flash",
                    "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 80, "completion_tokens": 5},
                }
                self.wfile.write(f"data: {json.dumps(c1)}\n\ndata: [DONE]\n\n".encode("utf-8"))

        srv = ThreadingHTTPServer(("127.0.0.1", 0), CompatHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            pool_cfg = {
                "endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
                "api_model": "deepseek-flash",
                "allow_empty_key": True,
                "supports_tool_choice_required": False,
                "stream_max_bytes": 128_000_000,
                "models": {
                    "fast": {"api_model": "deepseek-flash", "allow_empty_key": True, "description": "Fast solver"},
                    "pro": {"api_model": "deepseek-v4-pro", "allow_empty_key": True, "description": "Flagship"},
                },
            }
            cat = describe_available_models(pool_cfg)
            self.assertEqual([m["alias"] for m in cat], ["fast", "pro"])
            mclients = build_model_clients(pool_cfg, default_api_key="")
            self.assertEqual(mclients["pro"].model, "deepseek-v4-pro")

            resp = mclients["fast"].chat(
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {"type": "object", "properties": {}}}}],
                tool_choice="required",
            )
            self.assertEqual(seen_payloads[0]["tool_choice"], "auto")
            self.assertEqual(resp.cached_tokens, 80)
        finally:
            srv.shutdown()
            srv.server_close()


class TestSandboxesMemoryAndSkills(unittest.TestCase):
    def test_ownership_zero_spoiler_and_secret_stripping(self) -> None:
        self.assertFalse(is_detached_bg_command("python3 - <<'EOF'\nprint(3 & 1)\nEOF"))
        self.assertFalse(is_detached_bg_command("python3 -c 'print(0xff & 0x0f)' && echo ok 2>&1"))
        # Multiline double-quoted python3 -c with nested apostrophes, backslash-newline, and bitwise '&' must NOT false-positive!
        self.assertFalse(
            is_detached_bg_command(
                'cd workers/sat-alg && python3 -c "\n# check it\'s exact \\\nbits=[(v>>i)&1 for i in range(8)]\nprint(\'ok\', bits[0] & 1)\n"'
            )
        )
        self.assertTrue(is_detached_bg_command("python3 solve.py > out.log 2>&1 &"))
        self.assertTrue(is_detached_bg_command("nohup python3 solve.py > out.log 2>&1 &"))

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            store = TianwenStore(tdp / "db.sqlite3")
            ws = tdp / "ws"
            (ws / "workers" / "alg-sub").mkdir(parents=True)
            (ws / "workers" / "peer-sub").mkdir(parents=True)
            (ws / "shared").mkdir(parents=True)
            (ws / "memory").mkdir(parents=True)
            (ws / "shared" / "CHALLENGE.md").write_text("spec", encoding="utf-8")

            cid = store.create_campaign(
                title="test",
                challenge={},
                config={},
                workspace_dir=ws,
                max_model_calls=20,
                max_tool_calls=50,
            )
            store.register_agent(
                cid,
                name="alg-sub",
                role="subagent",
                owned_dir="workers/alg-sub",
                max_turns_per_wake=10,
                system_prompt="sys",
            )
            tk = SpecialistToolkit(
                store=store,
                campaign_id=cid,
                workspace_dir=ws,
                agent_name="alg-sub",
                role="subagent",
                owned_dir="workers/alg-sub",
                oracle=None,
                worker_python=sys.executable,
            )

            # Allowed own write & shared write; graceful missing-arg check on edit_file
            r1 = json.loads(tk.execute("write_file", {"path": "workers/alg-sub/a.py", "content": "print(1)\n"}))
            self.assertTrue(r1["ok"])
            r2 = json.loads(tk.execute("write_file", {"path": "shared/helper.py", "content": "X = 7\n"}))
            self.assertTrue(r2["ok"])
            r_miss = json.loads(tk.execute("edit_file", {"path": "workers/alg-sub/a.py", "target": "1"}))
            self.assertFalse(r_miss["ok"])
            self.assertIn("replacement", r_miss["error"])

            # Forbidden peer write, CHALLENGE.md overwrite, shared/plan.json write, memory/ write, and traversal
            for bad_path in (
                "workers/peer-sub/hack.py",
                "shared/CHALLENGE.md",
                "shared/plan.json",
                "memory/PRIMITIVES.md",
                "../escape.txt",
            ):
                r_bad = json.loads(tk.execute("write_file", {"path": bad_path, "content": "x"}))
                self.assertFalse(r_bad["ok"], f"Should have blocked {bad_path}")

            # Unbounded detached bg blocked; heredoc with bitwise & allowed
            res_unb = json.loads(tk.execute("run_shell", {"command": "sleep 5 &"}))
            self.assertFalse(res_unb["ok"])
            self.assertIn("timeout", res_unb["error"].lower())
            res_hd = json.loads(tk.execute("run_shell", {"command": "python3 - <<'EOF'\nprint(7 & 3)\nEOF"}))
            self.assertTrue(res_hd["ok"], res_hd)
            self.assertEqual(res_hd["stdout"].strip(), "3")

            # Zero-spoiler shell blocks & secret env stripping
            os.environ["ZHIPU_API_KEY"] = "secret_should_not_leak"
            try:
                for bad_cmd in (
                    "ls /opt/external_reference_repo",
                    "cat .local_zhipu_key",
                    "cat .local_kimi_key",
                    "echo $ZHIPU_API_KEY",
                ):
                    rb = json.loads(tk.execute("run_shell", {"command": bad_cmd}))
                    self.assertFalse(rb["ok"], f"Should have blocked {bad_cmd}")
                r_env = json.loads(
                    tk.execute(
                        "run_shell",
                        {
                            "command": (
                                "python3 -c \"import os, z3, pysat, numpy; "
                                "leaks = [k for k in os.environ if 'API_KEY' in k or 'SECRET' in k]; "
                                "print('LEAKS:', len(leaks), 'SOLVERS:', hasattr(z3, 'Solver'), hasattr(pysat, 'solvers'))\""
                            )
                        },
                    )
                )
                self.assertTrue(r_env["ok"], r_env)
                self.assertIn("LEAKS: 0", r_env["stdout"])
                self.assertIn("SOLVERS: True", r_env["stdout"])
            finally:
                os.environ.pop("ZHIPU_API_KEY", None)
            store.close()

    def test_four_layer_memory_caps_headroom_and_lossless_injection(self) -> None:
        fat_body = "# Graveyard\n" + ("- " + ("→" * 120) + "\n") * 12
        err = check_memory_write_budget("memory/GRAVEYARD.md", fat_body)
        self.assertIsNotNone(err)
        self.assertIn("trim at least", err)
        self.assertIn("Heaviest lines:", err)

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            ws = tdp / "ws"
            (ws / "lead").mkdir(parents=True)
            init_structured_memory(ws, LWE_DEMO_CFG)
            self.assertIn("Constructive Solver Cost", (ws / "memory/ACTIVE_LEDGER.md").read_text(encoding="utf-8"))
            self.assertIn("CLEAN-ROOM RULE", (ws / "memory/PRIMITIVES.md").read_text(encoding="utf-8"))

            store = TianwenStore(tdp / "mem.sqlite3")
            cid = store.create_campaign(title="mem", challenge=LWE_DEMO_CFG, config={}, workspace_dir=ws, max_model_calls=10, max_tool_calls=50)
            store.register_agent(cid, name="lead", role="lead", owned_dir="lead", max_turns_per_wake=6, system_prompt="sys")
            tk_lead = SpecialistToolkit(
                store=store, campaign_id=cid, workspace_dir=ws, agent_name="lead", role="lead", owned_dir="lead", oracle=None
            )

            # Oversized write to memory/PRIMITIVES.md (> 4096 bytes) rejected; uncapped memory/ARCHIVE_LOG.md accepts 20 KB
            r_big = json.loads(tk_lead.execute("write_file", {"path": "memory/PRIMITIVES.md", "content": "X" * 5000}))
            self.assertFalse(r_big["ok"])
            self.assertIn("Memory budget exceeded", r_big["error"])

            r_ok = json.loads(tk_lead.execute("write_file", {"path": "memory/PRIMITIVES.md", "content": "# Primitives\n- Lemma A: exact\n"}))
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["byte_cap"], 4096)
            self.assertEqual(r_ok["bytes_remaining"], 4096 - r_ok["utf8_bytes"])

            r_arch = json.loads(tk_lead.execute("write_file", {"path": "memory/ARCHIVE_LOG.md", "content": "H" * 20000}))
            self.assertTrue(r_arch["ok"])
            self.assertIsNone(memory_file_budget_meta("memory/ARCHIVE_LOG.md", "unlimited"))

            # Near-cap warning check (< 256B remaining)
            (ws / "memory/GRAVEYARD.md").write_text("G" * 2900, encoding="utf-8")
            btbl = format_memory_budget_status(ws)
            self.assertIn("2900/3072 B", btbl)
            self.assertIn("NEAR CAP", btbl)

            # Lossless per-file SHA injection: standard sees all 4; clean_room sees ONLY 3 (never ACTIVE_LEDGER!)
            txt_std, h_std = collect_memory_injection(ws, clean_room=False, last_hashes={}, force_all=True)
            self.assertIn("memory/PRIMITIVES.md", txt_std)
            self.assertIn("memory/ACTIVE_LEDGER.md", txt_std)
            self.assertIn("memory/GRAVEYARD.md", txt_std)
            self.assertIn("memory/ASSUMPTIONS.md", txt_std)
            self.assertNotIn("ARCHIVE_LOG.md", txt_std)

            # Unchanged hashes inject nothing (preserves KV cache)
            txt_std2, _ = collect_memory_injection(ws, clean_room=False, last_hashes=h_std, force_all=False)
            self.assertEqual(txt_std2, "")

            txt_cr, _ = collect_memory_injection(ws, clean_room=True, last_hashes={}, force_all=True)
            self.assertIn("Lemma A: exact", txt_cr)
            self.assertIn("memory/GRAVEYARD.md", txt_cr)
            self.assertIn("memory/ASSUMPTIONS.md", txt_cr)
            self.assertNotIn("memory/ACTIVE_LEDGER.md", txt_cr)
            self.assertEqual(parse_memory_hashes(""), {})
            store.close()

    def test_three_tier_isolation_zero_import_and_hermetic_clean_room(self) -> None:
        captured: list[dict] = []

        class CleanRoomMockHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                captured.append(req)
                msgs = req.get("messages") or []
                tool_count = sum(1 for m in msgs if m.get("role") == "tool")
                if tool_count == 0:
                    tcs = [
                        {"id": "c1", "type": "function", "function": {"name": "read_board", "arguments": json.dumps({"since_seq": 0})}},
                        {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "memory/ACTIVE_LEDGER.md"})}},
                        {"id": "c3", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "shared/lit/TRAILS.md"})}},
                        {"id": "c4", "type": "function", "function": {"name": "load_skill", "arguments": json.dumps({"name": "cryptanalytic-hypothesis"})}},
                    ]
                else:
                    tcs = [
                        {
                            "id": "c5",
                            "type": "function",
                            "function": {
                                "name": "post_board",
                                "arguments": json.dumps({"body": "@solver-a Orthogonal counter-assumption probe succeeded.", "kind": "redteam"}),
                            },
                        },
                        {"id": "c6", "type": "function", "function": {"name": "park_and_wait", "arguments": json.dumps({"summary": "pitched"})}},
                    ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                delta = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"index": i, "id": tc["id"], "type": "function", "function": tc["function"]} for i, tc in enumerate(tcs)],
                }
                chunk = {
                    "model": req.get("model"),
                    "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"))

        srv = ThreadingHTTPServer(("127.0.0.1", 0), CleanRoomMockHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                ws = tdp / "ws"
                for sub in ("workers/solver-a", "workers/verifier", "workers/clean-probe", "shared/lit", "results"):
                    (ws / sub).mkdir(parents=True, exist_ok=True)
                (ws / "shared" / "CHALLENGE.md").write_text("PUBLIC_SPEC\n", encoding="utf-8")
                (ws / "shared" / "lit" / "TRAILS.md").write_text("PRIOR_WAVE_ANCHOR_SECRET_777\n", encoding="utf-8")
                init_structured_memory(ws, LWE_DEMO_CFG)
                (ws / "memory" / "ACTIVE_LEDGER.md").write_text("SECRET_ACTIVE_LANE_CHATTER_999\n", encoding="utf-8")
                (ws / "memory" / "ASSUMPTIONS.md").write_text("- Assumption 1: byte-level enumeration only\n", encoding="utf-8")
                (ws / "memory" / "PRIMITIVES.md").write_text("- Primitive 1: verified algebraic lemma\n", encoding="utf-8")

                store = TianwenStore(tdp / "iso.sqlite3")
                llm_cfg = {
                    "endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
                    "api_model": "deepseek-flash",
                    "allow_empty_key": True,
                    "http2": False,
                    "stream": True,
                    "models": {
                        "glm-5.4": {"api_model": "glm-5.4", "reasoning_effort": "max", "allow_empty_key": True},
                    },
                }
                cid = store.create_campaign(title="iso", challenge=LWE_DEMO_CFG, config=llm_cfg, workspace_dir=ws, max_model_calls=30, max_tool_calls=60)
                store.register_agent(cid, name="solver-a", role="subagent", owned_dir="workers/solver-a", max_turns_per_wake=4, system_prompt="sys-a", isolation_mode="standard")
                store.register_agent(cid, name="verifier", role="subagent", owned_dir="workers/verifier", max_turns_per_wake=4, system_prompt="sys-v", isolation_mode="zero_import")
                store.register_agent(cid, name="clean-probe", role="subagent", owned_dir="workers/clean-probe", max_turns_per_wake=6, system_prompt="sys-cr", isolation_mode="clean_room", model_alias="glm-5.4")

                # A. Zero-import verifier checks: PYTHONPATH locked, shared/ write blocked, FINAL_VERIFIED_REPORT locked until oracle_passed > 0, audit ping-pong suppressed
                tk_ver = SpecialistToolkit(store=store, campaign_id=cid, workspace_dir=ws, agent_name="verifier", role="subagent", owned_dir="workers/verifier", oracle=None, isolation_mode="zero_import")
                tk_sol = SpecialistToolkit(store=store, campaign_id=cid, workspace_dir=ws, agent_name="solver-a", role="subagent", owned_dir="workers/solver-a", oracle=None, isolation_mode="standard")
                self.assertEqual(tk_ver._sanitized_env()["PYTHONPATH"], str((ws / "workers/verifier").resolve()))
                self.assertEqual(tk_sol._sanitized_env()["PYTHONPATH"], str(ws.resolve()))
                self.assertFalse(json.loads(tk_ver.execute("write_file", {"path": "shared/helper.py", "content": "x=1"}))["ok"])
                r_rep_locked = json.loads(tk_ver.execute("write_file", {"path": "results/FINAL_VERIFIED_REPORT.md", "content": "# Premature"}))
                self.assertFalse(r_rep_locked["ok"])
                self.assertIn("oracle_passed > 0", r_rep_locked["error"])
                store.update_campaign(cid, oracle_passed=1)
                self.assertTrue(json.loads(tk_ver.execute("write_file", {"path": "results/FINAL_VERIFIED_REPORT.md", "content": "# Verified"}))["ok"])
                store.update_campaign(cid, oracle_passed=0)

                # Peer kind='final' wakes nobody; kind='audit' skips zero_import verifier; peer @clean-probe mention skipped!
                self.assertEqual(json.loads(tk_sol.execute("post_board", {"body": "@verifier closing memo", "kind": "final"}))["woken_peers"], [])
                self.assertEqual(json.loads(tk_sol.execute("post_board", {"body": "@verifier @clean-probe confirmed bound", "kind": "audit"}))["woken_peers"], [])
                self.assertEqual(store.pending_wake_count(cid), 0)

                # B. Hermetic clean-room toolkit checks (list_files, grep_files, write_file, run_shell, web_search hidden)
                tk_cr = SpecialistToolkit(
                    store=store, campaign_id=cid, workspace_dir=ws, agent_name="clean-probe", role="subagent",
                    owned_dir="workers/clean-probe", oracle=None, enable_shell=True, enable_web_search=True, isolation_mode="clean_room",
                )
                self.assertNotIn("web_search", [t["function"]["name"] for t in tk_cr.tool_definitions()])
                self.assertTrue(json.loads(tk_cr.execute("read_file", {"path": "shared/CHALLENGE.md"}))["ok"])
                ls_cr = json.loads(tk_cr.execute("list_files", {"path": "."}))
                self.assertFalse(any("TRAILS.md" in e for e in ls_cr["entries"]))
                self.assertEqual(json.loads(tk_cr.execute("grep_files", {"pattern": "PRIOR_WAVE_ANCHOR_SECRET_777"}))["matches"], [])
                self.assertFalse(json.loads(tk_cr.execute("run_shell", {"command": "cat shared/lit/TRAILS.md"}))["ok"])

                # C. Full clean-room wake run: wipes stale history, routes to glm-5.4, injects owned_dir banner, blocks board/ledger/shared/lit, wakes solver-a at pri=3
                store.post_board_message(cid, author="solver-a", body="NOISY_BOARD_GROUPTHINK_888", mentions=[], kind="update")
                store.update_agent(
                    cid, "clean-probe", wake_count=2,
                    messages=[{"role": "system", "content": "sys-cr"}, {"role": "user", "content": "STALE_PRIOR_HISTORY_777"}],
                )
                runner = SpecialistRunner(
                    store=store,
                    client=OpenAIChatClient(llm_cfg, api_key=""),
                    model_clients=build_model_clients(llm_cfg, default_api_key=""),
                    campaign_id=cid,
                    workspace_dir=ws,
                    oracle=None,
                    llm_config=llm_cfg,
                    challenge=LWE_DEMO_CFG,
                )
                res = runner.run_wake(agent_name="clean-probe", wake_reason="Clean-room assignment from @lead", cancelled=lambda: False)
                self.assertEqual(res["stop_reason"], "parked")
                self.assertEqual(captured[0]["model"], "glm-5.4")
                self.assertEqual(captured[0]["reasoning_effort"], "max")
                first_blob = json.dumps(captured[0]["messages"])
                self.assertNotIn("STALE_PRIOR_HISTORY_777", first_blob)
                self.assertNotIn("NOISY_BOARD_GROUPTHINK_888", first_blob)
                self.assertNotIn("SECRET_ACTIVE_LANE_CHATTER_999", first_blob)
                self.assertIn("workers/clean-probe/", first_blob)
                self.assertIn("Assumption 1: byte-level enumeration only", first_blob)
                self.assertIn("Primitive 1: verified algebraic lemma", first_blob)

                tool_msgs = [m["content"] for m in captured[1]["messages"] if m.get("role") == "tool"]
                self.assertEqual(sum("Blocked in Cold Fresh-Slate" in t for t in tool_msgs), 3)
                skill_results = [json.loads(message) for message in tool_msgs]
                self.assertTrue(any(
                    result.get("ok") and result.get("name") == "cryptanalytic-hypothesis" and result.get("content")
                    for result in skill_results
                ))

                wakes = store.list_pending_wakes_scored(cid)
                self.assertEqual(len(wakes), 1)
                self.assertEqual(wakes[0]["agent_name"], "solver-a")
                self.assertEqual(wakes[0]["base_priority"], 3)
                store.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_safe_by_default_permissions_skills_and_plan_overview(self) -> None:
        lic_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Noncommercial", lic_text)
        self.assertIn("prior written permission", lic_text)
        self.assertNotIn("MIT License", lic_text)

        lead_prompt = build_lead_system_prompt(name="lead", owned_dir="lead", max_turns_per_wake=12, challenge=SPN_DEMO_CFG, available_models=[])
        sub_prompt = build_dynamic_subagent_prompt(
            name="exp-1", role_title="Algebraic Explorer", brief="Probe 2r equations.",
            isolation_mode="standard", owned_dir="workers/exp-1", max_turns_per_wake=12, challenge=SPN_DEMO_CFG,
        )
        self.assertIn("campaign-overview", lead_prompt)
        self.assertNotIn("campaign-overview", sub_prompt)

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            store = TianwenStore(tdp / "ov.sqlite3")
            ws = tdp / "ws"
            for sub in ("shared", "memory", "lead", "workers/exp-1"):
                (ws / sub).mkdir(parents=True)
            ext_skills = tdp / "custom_skills" / "custom-domain-skill"
            ext_skills.mkdir(parents=True)
            (ext_skills / "SKILL.md").write_text(
                "---\nname: custom-domain-skill\ndescription: Custom external domain skill.\n---\n# Custom Domain Body\n",
                encoding="utf-8",
            )
            ch_ext = json.loads(json.dumps(SPN_DEMO_CFG))
            ch_ext["team"]["extra_skills_dir"] = str(tdp / "custom_skills")
            cid = store.create_campaign(
                title="Overview & Safe Mode",
                challenge=ch_ext,
                config={"api_model": "mock-model", "api_key": "SHOULD_BE_REDACTED", "api_key_file": "/secret/path"},
                workspace_dir=ws,
                max_model_calls=30,
                max_tool_calls=80,
            )
            stored_cfg = store.get_campaign(cid)["config"]
            self.assertNotIn("api_key", stored_cfg)
            self.assertNotIn("api_key_file", stored_cfg)

            store.register_agent(cid, name="lead", role="lead", owned_dir="lead", max_turns_per_wake=10, system_prompt=lead_prompt)
            store.register_agent(cid, name="exp-1", role="subagent", owned_dir="workers/exp-1", max_turns_per_wake=10, system_prompt=sub_prompt)

            tk_lead = SpecialistToolkit(store=store, campaign_id=cid, workspace_dir=ws, agent_name="lead", role="lead", owned_dir="lead", oracle=None, challenge=ch_ext)
            tk_sub = SpecialistToolkit(
                store=store, campaign_id=cid, workspace_dir=ws, agent_name="exp-1", role="subagent",
                owned_dir="workers/exp-1", oracle=None, enable_shell=False, enable_web_search=False, challenge=ch_ext,
            )

            # Safe-by-default toolset omits run_shell, web_search, run_remote and blocks execution
            tnames = [t["function"]["name"] for t in tk_sub.tool_definitions()]
            self.assertNotIn("run_shell", tnames)
            self.assertNotIn("web_search", tnames)
            self.assertNotIn("run_remote", tnames)
            self.assertFalse(json.loads(tk_sub.execute("run_shell", {"command": "echo hi"}))["ok"])

            # Role-restricted skill + external skill
            self.assertTrue(json.loads(tk_lead.execute("load_skill", {"name": "campaign-overview"}))["ok"])
            self.assertFalse(json.loads(tk_sub.execute("load_skill", {"name": "campaign-overview"}))["ok"])
            self.assertIn("custom-domain-skill", discover_skills(extra_skills_dir=tdp / "custom_skills"))
            self.assertTrue(json.loads(tk_sub.execute("load_skill", {"name": "custom-domain-skill"}))["ok"])

            # Plan validation & Web UI security
            self.assertFalse(json.loads(tk_lead.execute("write_file", {"path": "shared/plan.json", "content": '{"goal": {}}'}))["ok"])
            valid_plan = {
                "goal": {"title": "Recover 3-round Toy SPN key", "line": "Warmup 2r then close 3r."},
                "tasks": {"exp-1": "Analyze nibble equations"},
                "threads": [{"id": "t-alg", "title": "Algebraic track", "goal": "Solve key nibbles.", "tasks": ["exp-1"]}],
            }
            self.assertTrue(json.loads(tk_lead.execute("write_file", {"path": "shared/plan.json", "content": json.dumps(valid_plan)}))["ok"])

            ui = make_http_server(store=store, coordinator=None, host="127.0.0.1", port=0)
            uport = ui.server_address[1]
            threading.Thread(target=ui.serve_forever, daemon=True).start()
            try:
                with urlopen(f"http://127.0.0.1:{uport}/api/campaign/{cid}") as resp_api:
                    api_payload = json.loads(resp_api.read().decode("utf-8"))
                self.assertEqual(api_payload["plan"]["goal"]["title"], "Recover 3-round Toy SPN key")
                self.assertNotIn("config", api_payload["campaign"])
                self.assertNotIn("workspace_dir", api_payload["campaign"])
                self.assertNotIn("knowledge_cards", api_payload)
                bad_req = Request(
                    f"http://127.0.0.1:{uport}/api/campaign/{cid}/toggle_pause",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx_err:
                    urlopen(bad_req)
                self.assertEqual(ctx_err.exception.code, 403)
            finally:
                ui.shutdown()
                ui.server_close()
            store.close()


class TestComputeCurriculumAndContextLifecycle(unittest.TestCase):
    def test_local_rss_guardrail_and_remote_ssh_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            ok_res = run_local_with_rss_guard(
                "python3 -c \"print('hello_rss_guard')\"",
                cwd=tdp, env=dict(os.environ), timeout_seconds=15, max_rss_gb=1.0, poll_interval=0.1, has_remote_nodes=True,
            )
            self.assertTrue(ok_res["ok"], ok_res)
            oom_res = run_local_with_rss_guard(
                "python3 -c \"import time; b = bytearray(140 * 1024 * 1024); b[0::4096] = bytes(len(b)//4096); time.sleep(5)\"",
                cwd=tdp, env=dict(os.environ), timeout_seconds=15, max_rss_gb=0.05, poll_interval=0.1, has_remote_nodes=True,
            )
            self.assertFalse(oom_res["ok"])
            self.assertTrue(oom_res["oom_killed"])
            self.assertIn("run_remote", oom_res["error"])

        compute_cfg = {
            "remote_nodes": [{
                "name": "compute-node-01",
                "ssh_host": "worker.example.invalid",
                "work_root": "/scratch/test_compute",
                "ram_gb": 1024,
            }],
        }
        nodes = parse_remote_nodes(compute_cfg)
        self.assertIn("compute-node-01", nodes)
        sec = format_compute_prompt_section(compute_cfg)
        self.assertIn("compute-node-01", sec)
        self.assertIn("1024 GB", sec)

        rws = "/scratch/test_compute/cid_test"
        for bad_cmd in (
            "ls /data/external_runs",
            "cat /etc/passwd",
            "ssh node02 hostname",
            "echo WishfulCryptanalysis",
            "cat ../../secret.txt",
            "cat ~/.ssh/id_rsa",
            "cat .local_example_key",
            "echo $ZHIPU_API_KEY",
            "nohup ./heavy 16 20 > out.txt &",
        ):
            self.assertIsNotNone(RemoteComputeExecutor._validate_remote_command(bad_cmd, rws), bad_cmd)
        self.assertIsNone(RemoteComputeExecutor._validate_remote_command("timeout 120 ./workers/solver/bench", rws))

        # SSH ControlMaster + 31s empty-stderr rc=255 retry with ControlMaster=no fallback + fetch_paths ownership check
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            ws = tdp / "ws"
            (ws / "workers" / "solver").mkdir(parents=True)
            ex = RemoteComputeExecutor(
                campaign_id="c_ssh",
                workspace_dir=ws,
                nodes={"n1": RemoteNodeSpec(name="n1", ssh_host="worker.example.invalid", work_root="/scratch/test_compute")},
            )
            seen_ssh_cmds: list[list[str]] = []
            mux_resets: list[str] = []
            clock = {"t": 100.0}

            def fake_run(cmd, **kw):
                seen_ssh_cmds.append(list(cmd))
                if "-O" in cmd and "exit" in cmd:
                    mux_resets.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "mkdir -p" in " ".join(cmd):
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                bash_calls = [c for c in seen_ssh_cmds if c[-1] == "bash -s"]
                if len(bash_calls) <= 2:
                    clock["t"] += 31.5
                    return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="")
                clock["t"] += 0.2
                return subprocess.CompletedProcess(cmd, 0, stdout="OK_OUT\n__TIANWEN_REMOTE_META__ rc=0 peak_kb=2048 killed=\n", stderr="")

            with mock.patch("tianwen_agent.compute.subprocess.run", side_effect=fake_run), mock.patch(
                "tianwen_agent.compute.time.monotonic", side_effect=lambda: clock["t"]
            ), mock.patch("tianwen_agent.compute.time.sleep"):
                res = ex.run(node_name="n1", command="echo OK_OUT", sync_paths=[])
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["ssh_retries"], 2)
            self.assertEqual(len(mux_resets), 2)
            self.assertIn("ControlMaster=no", " ".join([c for c in seen_ssh_cmds if c[-1] == "bash -s"][2]))

            store = TianwenStore(tdp / "comp.sqlite3")
            cid = store.create_campaign(title="comp", challenge=dict(LWE_DEMO_CFG, compute=compute_cfg), config={}, workspace_dir=ws, max_model_calls=20, max_tool_calls=50)
            store.register_agent(cid, name="solver", role="subagent", owned_dir="workers/solver", max_turns_per_wake=6, system_prompt="sys-sol")
            tk_sol = SpecialistToolkit(store=store, campaign_id=cid, workspace_dir=ws, agent_name="solver", role="subagent", owned_dir="workers/solver", oracle=None, compute_cfg=compute_cfg)
            fetched, errs = tk_sol.remote_executor._fetch_from_remote(
                nodes["compute-node-01"], ["workers/peer/steal.txt", "../escape.txt"], allowed_write_check=tk_sol._check_write_allowed
            )
            self.assertEqual(fetched, [])
            self.assertEqual(len(errs), 2)

            coord = TianwenCoordinator(store=store, llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_model": "m", "allow_empty_key": True}, api_key="")
            coord.sync_compute_profile(cid, {"local": {"max_shell_rss_gb": 6.0}, "remote_nodes": compute_cfg["remote_nodes"]})
            self.assertEqual(store.get_campaign(cid)["challenge"]["compute"]["local"]["max_shell_rss_gb"], 6.0)
            self.assertEqual(store.get_agent(cid, "solver")["messages"][0]["content"], "sys-sol")
            store.close()

    def test_curriculum_ladder_and_multi_seed_solver_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            oracle_script = tdp / "mock_seeded_oracle.py"
            oracle_script.write_text(
                "import json\n"
                "spec = json.load(open('/input/spec.json'))\n"
                "req_r = spec['target']['parameters']['rounds']\n"
                "w = spec['execution_output']\n"
                "ok = (w.get('rounds') == req_r and len(w.get('h0_hex','')) == 32 and w.get('m1_hex') != w.get('m2_hex'))\n"
                "print(json.dumps({'passed': ok, 'mismatches': [] if ok else ['bad'], 'verified_summary': {'rounds': req_r}}))\n",
                encoding="utf-8",
            )
            ch = {
                "oracle": {"script_path": str(oracle_script), "sha256": sha256_file(oracle_script), "parameters": {"rounds": 7}},
                "curriculum": {
                    "enabled": True,
                    "stages": [
                        {
                            "id": "stage_5r",
                            "label": "5r Seeded Warmup",
                            "oracle_parameters": {"rounds": 5},
                            "max_model_calls_share": 0.15,
                            "seeded_solver_gate": {
                                "enabled": True,
                                "num_seeds": 3,
                                "timeout_seconds": 15,
                                "distinct_fields": ["h0_hex"],
                                "require_distinct_xor_pair": ["m1_hex", "m2_hex"],
                            },
                        },
                        {"id": "stage_6r", "label": "6r Warmup", "oracle_parameters": {"rounds": 6}, "max_model_calls_share": 0.15},
                        {"id": "stage_7r", "label": "7r Final", "oracle_parameters": {"rounds": 7}, "is_final": True},
                    ],
                },
                "team": {"orchestration": "lead"},
            }
            ws = tdp / "ws"
            (ws / "workers" / "gate-solver").mkdir(parents=True)
            (ws / "lead").mkdir(parents=True)
            store = TianwenStore(tdp / "seed.sqlite3")
            cid = store.create_campaign(title="seed", challenge=ch, config={}, workspace_dir=ws, max_model_calls=100, max_tool_calls=100)
            store.register_agent(cid, name="lead", role="lead", owned_dir="lead", max_turns_per_wake=6, system_prompt="sys-lead")
            store.register_agent(cid, name="gate-solver", role="subagent", owned_dir="workers/gate-solver", max_turns_per_wake=6, system_prompt="sys-s")

            (ws / "workers/gate-solver/static_cheat.py").write_text(
                "import json\nprint(json.dumps({'rounds': 5, 'h0_hex': 'aa'*16, 'm1_hex': '00'*16, 'm2_hex': '01' + '00'*15}))\n",
                encoding="utf-8",
            )
            (ws / "workers/gate-solver/good_solver.py").write_text(
                "import argparse, hashlib, json\n"
                "ap = argparse.ArgumentParser(); ap.add_argument('--seed', type=int, required=True); s = ap.parse_args().seed\n"
                "h0 = hashlib.sha256(f'h0:{s}'.encode()).hexdigest()[:32]\n"
                "m1 = hashlib.sha256(f'm1:{s}'.encode()).hexdigest()[:32]\n"
                "m2 = hashlib.sha256(f'm2:{s}'.encode()).hexdigest()[:32]\n"
                "print(json.dumps({'rounds': 5, 'h0_hex': h0, 'm1_hex': m1, 'm2_hex': m2}))\n",
                encoding="utf-8",
            )

            oracle = PinnedOracle(ch["oracle"])
            tk = SpecialistToolkit(
                store=store, campaign_id=cid, workspace_dir=ws, agent_name="gate-solver", role="subagent",
                owned_dir="workers/gate-solver", oracle=oracle, challenge=ch,
            )
            # Static witness & constant cheat script rejected; genuine multi-seed solver passes & wakes @lead
            r_static = json.loads(tk.execute("verify_oracle", {"witness": {"rounds": 5, "h0_hex": "aa" * 16, "m1_hex": "00" * 16, "m2_hex": "01" + "00" * 15}}))
            self.assertFalse(r_static["passed"])
            self.assertIn("seeded_solver_script_required", r_static["mismatches"])
            r_cheat = json.loads(tk.execute("verify_oracle", {"solver_script": "workers/gate-solver/static_cheat.py"}))
            self.assertFalse(r_cheat["passed"])
            self.assertIn("duplicate_h0_hex_across_seeds", r_cheat["mismatches"])
            r_good = json.loads(tk.execute("verify_oracle", {"solver_script": "workers/gate-solver/good_solver.py"}))
            self.assertTrue(r_good["passed"], r_good)
            self.assertEqual(r_good["advanced_to_stage"], "stage_6r")
            self.assertEqual(store.get_campaign(cid)["curriculum_stage_idx"], 1)
            self.assertEqual(store.get_campaign(cid)["oracle_passed"], 0)

            # Budget-cap auto-advance from stage_6r (cap=15) -> stage_7r, then final stage pass sets oracle_passed=1
            store.update_campaign(cid, used_model_calls=20, curriculum_stage_start_calls=0)
            coord = TianwenCoordinator(store=store, llm_config={"endpoint": "http://127.0.0.1:9/v1", "api_model": "m", "allow_empty_key": True}, api_key="")
            self.assertTrue(coord._maybe_advance_curriculum_by_budget(cid, store.get_campaign(cid), ch, lambda *_: None, 1.0))
            self.assertEqual(store.get_campaign(cid)["curriculum_stage_idx"], 2)

            r_fin = json.loads(tk.execute("verify_oracle", {"witness": {"rounds": 7, "h0_hex": "bb" * 16, "m1_hex": "00" * 16, "m2_hex": "02" + "00" * 15}}))
            self.assertTrue(r_fin["passed"])
            self.assertTrue(r_fin["stage_is_final"])
            self.assertEqual(store.get_campaign(cid)["oracle_passed"], 1)
            store.close()

    def test_preserved_thinking_compaction_live_peek_and_wrapup_grace(self) -> None:
        # 1. Microcompact & safe_compact_messages never orphan tool pairs
        big = "X" * 4000
        msgs = [{"role": "system", "content": "sys"}]
        for i in range(6):
            msgs.append({"role": "user", "content": f"wake {i} " + ("u" * 200)})
            msgs.append({"role": "assistant", "content": "", "reasoning_content": f"rc_{i}", "tool_calls": [{"id": f"c_{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": f"c_{i}", "content": big})
        mc_msgs, changed = microcompact_old_tool_outputs(msgs, keep_recent=3, min_tool_chars=2400)
        self.assertTrue(changed)
        self.assertIn("[MICROCOMPACTED tool output:", mc_msgs[3]["content"])
        comp_msgs, did_compact = safe_compact_messages(
            mc_msgs, owned_dir="workers/sub1", keep_recent=4, threshold_chars=9_999_999, last_prompt_tokens=350_000, threshold_tokens=320_000
        )
        self.assertTrue(did_compact)
        for idx, m in enumerate(comp_msgs):
            if m["role"] == "tool":
                prev = comp_msgs[idx - 1]
                self.assertTrue(prev["role"] == "tool" or (prev["role"] == "assistant" and prev.get("tool_calls")))
        pruned = strip_old_reasoning(comp_msgs, keep_last_n=2)
        self.assertNotIn("reasoning_content", pruned[2])

        # 2. Preserved thinking + length continuation + mid-wake live board peek
        seen_payloads: list[dict] = []

        class PeekAndPreservedClient:
            model = "mock-glm54"
            config = {"thinking": {"type": "enabled", "clear_thinking": False}, "per_call_max_tokens": 128000}

            def __init__(self):
                self.calls = 0

            def chat(self, *, messages, tools=None, reasoning_effort=None, tool_choice=None, max_tokens=None, **kw):
                self.calls += 1
                seen_payloads.append({"max_tokens": max_tokens, "effort": reasoning_effort, "messages": list(messages)})
                if self.calls == 1:
                    return LLMResponse(
                        message={"role": "assistant", "content": "", "reasoning_content": "step_1"},
                        finish_reason="length", model="mock-glm54", http_version="HTTP/1.1",
                        prompt_tokens=100, cached_tokens=0, completion_tokens=128000, reasoning_tokens=128000, elapsed_sec=0.05,
                    )
                if self.calls == 2:
                    return LLMResponse(
                        message={"role": "assistant", "content": "", "reasoning_content": "step_2", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]},
                        finish_reason="tool_calls", model="mock-glm54", http_version="HTTP/1.1",
                        prompt_tokens=150, cached_tokens=80, completion_tokens=30, reasoning_tokens=15, elapsed_sec=0.05,
                    )
                return LLMResponse(
                    message={"role": "assistant", "content": "", "reasoning_content": "step_3", "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "park_and_wait", "arguments": json.dumps({"summary": "done"})}}]},
                    finish_reason="tool_calls", model="mock-glm54", http_version="HTTP/1.1",
                    prompt_tokens=200, cached_tokens=140, completion_tokens=25, reasoning_tokens=10, elapsed_sec=0.05,
                )

        # 3. Wrap-up grace turn client
        grace_tools_seen: list[list[str]] = []

        class CapHittingClient:
            model = "mock-glm54"
            config = {"thinking": {"type": "enabled", "clear_thinking": False}}

            def __init__(self):
                self.calls = 0

            def chat(self, *, messages, tools=None, **kw):
                self.calls += 1
                grace_tools_seen.append([t["function"]["name"] for t in (tools or [])])
                if self.calls <= 2:
                    return LLMResponse(
                        message={"role": "assistant", "content": "", "tool_calls": [{"id": f"c{self.calls}", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]},
                        finish_reason="tool_calls", model="mock-glm54", http_version="HTTP/1.1",
                        prompt_tokens=50, cached_tokens=0, completion_tokens=10, reasoning_tokens=0, elapsed_sec=0.02,
                    )
                return LLMResponse(
                    message={
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"id": "cw_bad", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "workers/sub2/extra.py", "content": "x=1"})}},
                            {"id": "cw_ok", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "workers/sub2/CHECKPOINT_NOTES.md", "content": "Saved progress!"})}},
                            {"id": "cp", "type": "function", "function": {"name": "post_board", "arguments": json.dumps({"kind": "update", "body": "Verified rank=12"})}},
                        ],
                    },
                    finish_reason="tool_calls", model="mock-glm54", http_version="HTTP/1.1",
                    prompt_tokens=80, cached_tokens=50, completion_tokens=30, reasoning_tokens=0, elapsed_sec=0.02,
                )

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            ws = tdp / "ws"
            (ws / "workers" / "sub1").mkdir(parents=True)
            (ws / "workers" / "sub2").mkdir(parents=True)
            store = TianwenStore(tdp / "life.sqlite3")
            cid = store.create_campaign(title="life", challenge={"team": {"orchestration": "lead"}}, config={}, workspace_dir=ws, max_model_calls=30, max_tool_calls=30)
            store.register_agent(cid, name="sub1", role="subagent", owned_dir="workers/sub1", max_turns_per_wake=6, system_prompt="sys")
            store.register_agent(cid, name="sub2", role="subagent", owned_dir="workers/sub2", max_turns_per_wake=2, system_prompt="sys")

            orig_exec = SpecialistToolkit.execute
            posted_peer = {"done": False}

            def _hooked_exec(tk_self, name, args, **kw):
                out = orig_exec(tk_self, name, args, **kw)
                if not posted_peer["done"] and tk_self.agent_name == "sub1" and name == "list_files":
                    posted_peer["done"] = True
                    store.post_board_message(cid, author="verifier", body="Rank already settled = 12, do not duplicate!", mentions=[], kind="audit")
                return out

            runner1 = SpecialistRunner(
                store=store, client=PeekAndPreservedClient(), campaign_id=cid, workspace_dir=ws, oracle=None,
                llm_config={
                    "thinking": {"type": "enabled", "clear_thinking": False},
                    "preserve_reasoning_content": True,
                    "default_reasoning_effort": "max",
                    "continue_on_length_truncation": True,
                    "keep_reasoning_last_n": 1,
                },
                challenge={},
            )
            SpecialistToolkit.execute = _hooked_exec
            try:
                store.update_agent(cid, "sub1", wake_count=2)
                res1 = runner1.run_wake(agent_name="sub1", wake_reason="Follow-up sprint", cancelled=lambda: False)
            finally:
                SpecialistToolkit.execute = orig_exec

            self.assertEqual(res1["stop_reason"], "parked")
            last_tool_msg = [m for m in seen_payloads[-1]["messages"] if m.get("role") == "tool"][-1]
            self.assertIn("[LIVE BOARD UPDATE", last_tool_msg["content"])
            ag1 = store.get_agent(cid, "sub1")
            self.assertEqual([m.get("reasoning_content") for m in ag1["messages"] if m.get("role") == "assistant"], ["step_1", "step_2", "step_3"])

            runner2 = SpecialistRunner(
                store=store, client=CapHittingClient(), campaign_id=cid, workspace_dir=ws, oracle=None,
                llm_config={"enable_wrapup_grace_turn": True, "thinking": {"type": "enabled", "clear_thinking": False}},
                challenge={},
            )
            res2 = runner2.run_wake(agent_name="sub2", wake_reason="Deep sprint", cancelled=lambda: False)
            self.assertEqual(res2["stop_reason"], "posted_grace")
            self.assertEqual(set(grace_tools_seen[2]), {"write_file", "post_board", "park_and_wait"})
            self.assertFalse((ws / "workers/sub2/extra.py").exists())
            self.assertTrue((ws / "workers/sub2/CHECKPOINT_NOTES.md").is_file())
            store.close()

    def test_wake_queue_anti_starvation_quota_and_outage_freezes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            store = TianwenStore(tdp / "wake.sqlite3")
            cid = store.create_campaign(title="wake", challenge={}, config={}, workspace_dir=tdp / "ws", max_model_calls=100, max_tool_calls=200)
            t0 = 1_700_000_000.0
            for name, role, wakes, updated in [
                ("lead", "lead", 3, t0 - 600.0),          # meta-role (excluded from wake-deficit boost)
                ("vet-a", "subagent", 11, t0 - 10.0),     # chatty veteran, just parked
                ("vet-b", "subagent", 10, t0 - 15.0),
                ("starved-a", "subagent", 5, t0 - 1200.0),
                ("starved-b", "subagent", 5, t0 - 1500.0),
                ("verifier", "subagent", 11, t0 - 5.0),
            ]:
                store.register_agent(cid, name=name, role=role, owned_dir=f"workers/{name}" if name != "lead" else "lead", max_turns_per_wake=12, system_prompt="sys")
                store._conn.execute("UPDATE agents SET wake_count = ?, updated_at = ?, state = 'waiting' WHERE campaign_id = ? AND name = ?", (wakes, updated, cid, name))
            store._conn.commit()

            def add_wake(agent: str, pri: int, created_at: float, reason: str = "test") -> None:
                store._conn.execute(
                    "INSERT INTO wake_queue (campaign_id, agent_name, reason, triggered_by_seq, priority, status, created_at) VALUES (?, ?, ?, 1, ?, 'pending', ?)",
                    (cid, agent, reason, pri, created_at),
                )
                store._conn.commit()

            # Protected bands: pri=1 Oracle > pri=2 Operator/@lead > pri=10 starved subagent
            add_wake("starved-a", pri=10, created_at=t0 - 3600.0)
            add_wake("vet-a", pri=2, created_at=t0 - 1.0)
            add_wake("verifier", pri=1, created_at=t0)
            self.assertEqual([s["agent_name"] for s in store.list_pending_wakes_scored(cid, now=t0)], ["verifier", "vet-a", "starved-a"])

            # True ready-wait aging + deficit boost overtakes coalesced-while-busy veteran; @lead gets 0 fairness_boost
            store._conn.execute("DELETE FROM wake_queue WHERE campaign_id = ?", (cid,))
            add_wake("vet-a", pri=3, created_at=t0 - 900.0)
            add_wake("starved-a", pri=10, created_at=t0 - 1080.0)
            scored = store.list_pending_wakes_scored(cid, now=t0)
            self.assertEqual(scored[0]["agent_name"], "starved-a")
            self.assertAlmostEqual(scored[1]["ready_wait_sec"], 10.0, places=1)

            store._conn.execute("DELETE FROM wake_queue WHERE campaign_id = ?", (cid,))
            add_wake("lead", pri=5, created_at=t0 - 30.0)
            add_wake("starved-b", pri=5, created_at=t0 - 30.0)
            scored2 = store.list_pending_wakes_scored(cid, now=t0)
            self.assertEqual(scored2[0]["agent_name"], "starved-b")
            self.assertEqual(scored2[1]["fairness_boost"], 0.0)
            store.close()

        # Quota exhaustion freeze-pause & 6-streak network outage freeze-pause
        mode = {"status": 429, "body": '{"error":{"code":"1310","message":"您已达到每周/每月使用上限"}}', "calls": 0}

        class FreezeHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(n)
                mode["calls"] += 1
                self.send_response(mode["status"])
                self.end_headers()
                self.wfile.write(mode["body"].encode("utf-8"))

        srv = ThreadingHTTPServer(("127.0.0.1", 0), FreezeHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                store = TianwenStore(tdp / "freeze.sqlite3")
                llm_cfg = {
                    "endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
                    "api_model": "mock-pro",
                    "allow_empty_key": True,
                    "http2": False,
                    "stream": True,
                    "retry_limit": 0,
                    "in_turn_transport_retry_limit": 0,
                }
                coord = TianwenCoordinator(store=store, llm_config=llm_cfg, api_key="")
                cid_q = coord.create_campaign(challenge=SPN_DEMO_CFG, workspace_root=tdp / "camps", max_model_calls=20, max_tool_calls=40)
                fin_q = coord.run_campaign(cid_q, install_signal_handlers=False, log_fn=lambda *_: None)
                self.assertEqual(fin_q["status"], "paused")
                self.assertEqual(fin_q["stop_reason"], "quota_exhausted")
                self.assertEqual(fin_q["used_model_calls"], 0)
                self.assertEqual(mode["calls"], 1)
                self.assertEqual(store.pending_wake_count(cid_q), 1)

                mode.update({"status": 503, "body": "Service Unavailable", "calls": 0})
                cid_n = coord.create_campaign(challenge=SPN_DEMO_CFG, workspace_root=tdp / "camps", max_model_calls=20, max_tool_calls=40)
                fin_n = coord.run_campaign(cid_n, install_signal_handlers=False, log_fn=lambda *_: None)
                self.assertEqual(fin_n["status"], "paused")
                self.assertEqual(fin_n["stop_reason"], "network_outage")
                self.assertEqual(mode["calls"], 6)
                self.assertEqual(store.pending_wake_count(cid_n), 1)
                self.assertEqual(store.get_agent(cid_n, "lead")["wake_count"], 0)
                store.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_web_research_ssrf_mcp_relaxation_and_cached_grep(self) -> None:
        resolve_address = socket.getaddrinfo

        def resolve_fixture(host, port, *args, **kwargs):
            if host == "eprint.iacr.org":
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port or 0))]
            if host == "127.0.0.1":
                return resolve_address(host, port, *args, **kwargs)
            raise socket.gaierror(f"No test DNS fixture for {host}")

        resolver_patch = mock.patch("tianwen_agent.web_tools.socket.getaddrinfo", side_effect=resolve_fixture)
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)

        for bad_url in [
            "http://127.0.0.1:8798/api/campaigns",
            "http://localhost:8080/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.1/admin",
            "file:///etc/passwd",
            "https://dayancryptolab.github.io/WishfulCryptanalysis/",
        ]:
            ok, _ = is_safe_public_url(bad_url)
            self.assertFalse(ok, bad_url)
        self.assertTrue(is_safe_public_url("https://eprint.iacr.org/2022/731")[0])

        long_q = "rebound attack AES Matyas-Meyer-Oseas collision 7 rounds differential trail feed-forward"
        self.assertLessEqual(len(compact_search_query(long_q, max_chars=70)), 70)
        self.assertEqual(len(relax_academic_query(long_q, max_terms=4).split()), 4)

        inner = json.dumps([{"title": "Paper A", "link": "https://eprint.iacr.org/2022/731", "content": "ok"}])
        sse_raw = "data:" + json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": json.dumps(inner)}]}}) + "\n"
        self.assertEqual(_unwrap_mcp_payload(sse_raw)[0]["title"], "Paper A")

        mcp_calls = {"search": 0, "fetch": 0, "init": 0}
        long_doc = ("INTRO " * 900) + "\nSECTION 4 TABLE 1: complexity comparison is 2^34.\n" + ("MIDDLE " * 1500) + "\nAPPENDIX B: Key schedule notes.\n"

        class MockMCPHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                method = req.get("method")
                is_reader = self.path.endswith("/reader")
                if method == "initialize":
                    mcp_calls["init"] += 1
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2024-11-05"}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Mcp-Session-Id", f"sid-{mcp_calls['init']}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "notifications/initialized":
                    self.send_response(200)
                    self.end_headers()
                    return
                if method == "tools/list":
                    tname = "webReader" if is_reader else "web_search_prime"
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"tools": [{"name": tname}]}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "tools/call":
                    if is_reader:
                        mcp_calls["fetch"] += 1
                        payload_text = json.dumps(json.dumps({"title": "Long Crypto Paper", "content": long_doc}))
                    else:
                        mcp_calls["search"] += 1
                        if mcp_calls["search"] == 1:
                            self.send_response(404)
                            self.end_headers()
                            self.wfile.write(b"session expired")
                            return
                        items = [
                            {"title": "Triangulating Rebound", "link": "https://eprint.iacr.org/2022/731", "content": "Super-Sbox"},
                            {"title": "Spoiler WishfulCryptanalysis", "link": "https://dayancryptolab.github.io/WishfulCryptanalysis/", "content": "secret"},
                        ]
                        payload_text = json.dumps(json.dumps(items))
                    sse = ("data: " + json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": payload_text}]}}) + "\n").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockMCPHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            wc = WebResearchClient(
                zhipu_api_key="dummy-key",
                mcp_search_url=f"http://127.0.0.1:{port}/search",
                mcp_reader_url=f"http://127.0.0.1:{port}/reader",
            )
            self.assertFalse(wc.search(query="WishfulCryptanalysis benchmark")["ok"])
            r1 = wc.search(query="AES rebound super-sbox", source="web")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["count"], 1)
            self.assertTrue(wc.search(query="AES rebound super-sbox", source="web").get("cached"))

            f0 = wc.fetch(url="https://eprint.iacr.org/2025/792.pdf", max_chars=2000)
            self.assertTrue(f0["ok"] and f0["truncated"])
            fg = wc.fetch(url="https://eprint.iacr.org/2025/792.pdf", grep="TABLE 1|APPENDIX B", max_chars=2000)
            self.assertTrue(fg["ok"] and fg.get("cached"))
            self.assertEqual(fg["grep_matches"], 2)
            fo = wc.fetch(url="https://eprint.iacr.org/2025/792.pdf", offset=5200, max_chars=1500)
            self.assertTrue(fo["ok"] and fo.get("cached"))
            self.assertEqual(mcp_calls["fetch"], 1)
        finally:
            srv.shutdown()
            srv.server_close()


class TestDynamicLeadOrchestratorEndToEnd(unittest.TestCase):
    def test_lead_prompt_purity_and_full_dynamic_lifecycle(self) -> None:
        lead_sp = build_lead_system_prompt(
            name="lead",
            owned_dir="lead",
            max_turns_per_wake=16,
            challenge={
                "title": "Generic Toy Target",
                "target_complexity_short": "< 2^30",
                "specification_markdown": "Find x != y with F(x) == F(y).",
                "oracle": {"witness_schema": {"x": "hex", "y": "hex"}},
            },
            available_models=[{"alias": "pro-model", "api_model": "deepseek-v4-pro", "provider_host": "mock", "is_default": True}],
        ).lower()
        for forbidden in ("theorist-diff", "theorist-mitm", "steward/", "rebound", "mixcolumns", "shiftrows", "keccak", "t-table", "bitslic"):
            self.assertNotIn(forbidden, lead_sp)
        for core_prim in ("spawn_agent", "send_to_agent", "kill_agent", "switch_model", "wait_for_agents", "zero_import", "clean_room", "memory/primitives.md"):
            self.assertIn(core_prim, lead_sp)

        seen_agent_models: list[tuple[str, str]] = []
        clean_room_prompts: list[str] = []
        agent_step: dict[str, int] = {}
        lock = threading.Lock()

        class DynamicE2EHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                msgs = req.get("messages") or []
                sys_txt = str((msgs[0].get("content") if msgs else "") or "")
                last_user = str(next((m.get("content") for m in reversed(msgs) if m.get("role") == "user"), "") or "")

                if "You are `lead`" in sys_txt:
                    ag = "lead"
                else:
                    m = re.search(r"You are subagent `([^`]+)`", sys_txt)
                    ag = m.group(1) if m else "unknown"

                with lock:
                    step = agent_step.get(ag, 0) + 1
                    agent_step[ag] = step
                    seen_agent_models.append((ag, str(req.get("model") or "")))
                    if ag == "fresh-synth":
                        clean_room_prompts.append(last_user)

                tcs = []
                if ag == "lead":
                    if step == 1:
                        tcs = [
                            {"id": "l1_ls", "name": "list_agents", "arguments": {}},
                            {
                                "id": "l1_sp1",
                                "name": "spawn_agent",
                                "arguments": {
                                    "name": "explorer",
                                    "role_title": "Structural & Algebraic Explorer",
                                    "brief": "Test your assigned slice in code and report exact bounds.",
                                    "model": "fast-model",
                                    "tasks": ["Slice A: uniform ansatz", "Slice B: local algebraic core"],
                                    "max_turns_per_wake": 8,
                                },
                            },
                            {
                                "id": "l1_spv",
                                "name": "spawn_agent",
                                "arguments": {
                                    "name": "verifier",
                                    "role_title": "Zero-Import Feasibility Verifier",
                                    "brief": "Build standalone reference in workers/verifier/ and map open windows.",
                                    "isolation": "zero_import",
                                    "model": "pro-model",
                                    "max_turns_per_wake": 8,
                                },
                            },
                            {
                                "id": "l1_plan",
                                "name": "write_file",
                                "arguments": {
                                    "path": "shared/plan.json",
                                    "content": json.dumps(
                                        {
                                            "goal": {"title": "Recover short-error LWE secret", "line": "Compare slices and verify witness."},
                                            "tasks": {"explorer-1": "Test Slice A", "explorer-2": "Test Slice B", "verifier": "Zero-import check"},
                                            "threads": [
                                                {"id": "t-exp", "title": "Algebraic slices", "goal": "Bound complexity.", "tasks": ["explorer-1", "explorer-2"]},
                                                {"id": "t-ver", "title": "Verification", "goal": "Audit claims.", "tasks": ["verifier"]},
                                            ],
                                        }
                                    ),
                                },
                            },
                            {"id": "l1_w", "name": "wait_for_agents", "arguments": {"summary": "Waiting on Wave 1 explorers + verifier"}},
                        ]
                    elif step == 2:
                        tcs = [
                            {
                                "id": "l2_prim",
                                "name": "write_file",
                                "arguments": {
                                    "path": "memory/PRIMITIVES.md",
                                    "content": "# Primitives\n- Local core rank drops by 8 bits under Slice B (`workers/explorer-2/core.py`).\n",
                                },
                            },
                            {"id": "l2_kill", "name": "kill_agent", "arguments": {"name": "explorer-1", "reason": "Slice A proven >= 2^80 dead end"}},
                            {"id": "l2_sw", "name": "switch_model", "arguments": {"name": "explorer-2", "model": "hetero-glm", "reason": "Heterogeneous closure"}},
                            {
                                "id": "l2_send",
                                "name": "send_to_agent",
                                "arguments": {"name": "explorer-2", "message": "Close full LWE witness and submit to verify_oracle!"},
                            },
                            {
                                "id": "l2_cr",
                                "name": "spawn_agent",
                                "arguments": {
                                    "name": "fresh-synth",
                                    "role_title": "Clean-Room Assumption Inverter",
                                    "brief": "Recover the LWE secret strictly below target complexity.",
                                    "isolation": "clean_room",
                                    "model": "pro-model",
                                    "max_turns_per_wake": 8,
                                },
                            },
                            {"id": "l2_w", "name": "wait_for_agents", "arguments": {"summary": "Waiting on explorer-2 + fresh-synth"}},
                        ]
                    else:
                        tcs = [{"id": f"l{step}_w", "name": "wait_for_agents", "arguments": {"summary": "Final sign-off complete"}}]
                elif ag == "explorer-1":
                    tcs = [
                        {"id": "e1_f", "name": "write_file", "arguments": {"path": "workers/explorer-1/dead.py", "content": "BOUND = 80\n"}},
                        {"id": "e1_p", "name": "post_board", "arguments": {"body": "ACTIVE_NOISE_MARKER: Slice A >= 2^80.", "kind": "update"}},
                        {"id": "e1_pk", "name": "park_and_wait", "arguments": {"summary": "Slice A >= 2^80"}},
                    ]
                elif ag == "explorer-2":
                    if step == 1:
                        tcs = [
                            {"id": "e2_f", "name": "write_file", "arguments": {"path": "workers/explorer-2/core.py", "content": "RANK_DROP = 8\n"}},
                            {"id": "e2_p", "name": "post_board", "arguments": {"body": "Slice B local core verified at rank drop 8.", "kind": "update"}},
                            {"id": "e2_pk", "name": "park_and_wait", "arguments": {"summary": "Slice B ready"}},
                        ]
                    else:
                        tcs = [
                            {"id": "e2_p2", "name": "post_board", "arguments": {"body": "@explorer-1 @verifier Closing LWE witness now!", "kind": "update"}},
                            {"id": "e2_or", "name": "verify_oracle", "arguments": {"witness": TEST_VALID_LWE_WITNESS}},
                            {"id": "e2_pk2", "name": "park_and_wait", "arguments": {"summary": "Oracle certified OK!"}},
                        ]
                elif ag == "fresh-synth":
                    tcs = [
                        {"id": "fs_p", "name": "post_board", "arguments": {"body": "Clean-room check complete.", "kind": "redteam"}},
                        {"id": "fs_pk", "name": "park_and_wait", "arguments": {"summary": "Clean-room done"}},
                    ]
                elif ag == "verifier":
                    if step == 1:
                        tcs = [
                            {"id": "v1_bad", "name": "write_file", "arguments": {"path": "shared/leak.py", "content": "NO\n"}},
                            {"id": "v1_ok", "name": "write_file", "arguments": {"path": "workers/verifier/ref.py", "content": "OK = True\n"}},
                            {"id": "v1_p", "name": "post_board", "arguments": {"body": "Open sub-target window confirmed.", "kind": "update"}},
                            {"id": "v1_pk", "name": "park_and_wait", "arguments": {"summary": "Window mapped"}},
                        ]
                    else:
                        tcs = [
                            {"id": "v2_rep", "name": "write_file", "arguments": {"path": "results/FINAL_VERIFIED_REPORT.md", "content": "# Final Verified Report\nCertified!\n"}},
                            {"id": "v2_pk", "name": "park_and_wait", "arguments": {"summary": "Final report written"}},
                        ]

                payload = _sse_chunks_for_reply(tool_calls=tcs, finish_reason="tool_calls")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), DynamicE2EHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                store = TianwenStore(tdp / "dyn.sqlite3")
                ep = f"http://127.0.0.1:{port}/v1/chat/completions"
                llm_cfg = {
                    "endpoint": ep,
                    "api_model": "deepseek-flash-mock",
                    "allow_empty_key": True,
                    "http2": False,
                    "stream": True,
                    "tool_stream": True,
                    "models": {
                        "fast-model": {"api_model": "deepseek-flash-mock", "allow_empty_key": True},
                        "pro-model": {"api_model": "deepseek-pro-mock", "allow_empty_key": True},
                        "hetero-glm": {"api_model": "glm-5.4-mock", "allow_empty_key": True},
                    },
                }
                dyn_ch = json.loads(json.dumps(LWE_DEMO_CFG))
                dyn_ch["team"].update({"lead_model": "pro-model", "parallel": 3, "max_active_subagents": 6, "max_model_calls": 40, "max_tool_calls": 120})
                coord = TianwenCoordinator(store=store, llm_config=llm_cfg, api_key="")
                cid = coord.create_campaign(challenge=dyn_ch, workspace_root=tdp / "camps")
                final = coord.run_campaign(cid, install_signal_handlers=False, log_fn=lambda *_: None)

                self.assertEqual(final["status"], "solved")
                self.assertEqual(final["stop_reason"], "oracle_certified_ok")
                self.assertEqual(final["oracle_passed"], 1)

                ws = Path(final["workspace_dir"])
                ag_e1 = store.get_agent(cid, "explorer-1")
                self.assertEqual(ag_e1["state"], "killed")
                self.assertEqual(ag_e1["wake_count"], 1)
                self.assertTrue((ws / "workers/explorer-1/dead.py").is_file())

                # Verify working-agent kill guard refuses killing an actively working subagent unless force=True
                store.update_agent(cid, "explorer-2", state="working", current_activity="llm:t2/8(glm-5.4-mock:max)")
                tk_lead = SpecialistToolkit(store=store, campaign_id=cid, workspace_dir=ws, agent_name="lead", role="lead", owned_dir="lead", oracle=None, challenge=dyn_ch)
                refused = json.loads(tk_lead.execute("kill_agent", {"name": "explorer-2", "reason": "thought it stalled"}))
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["busy_not_killed"][0]["name"], "explorer-2")
                store.recover_after_crash(cid)
                self.assertEqual(store.get_agent(cid, "explorer-2")["state"], "waiting")

                self.assertEqual([m for (a, m) in seen_agent_models if a == "explorer-2"], ["deepseek-flash-mock", "glm-5.4-mock"])
                self.assertTrue(all(m == "deepseek-pro-mock" for (a, m) in seen_agent_models if a == "lead"))
                self.assertIn("Local core rank drops by 8 bits", clean_room_prompts[0])
                self.assertNotIn("ACTIVE_NOISE_MARKER", clean_room_prompts[0])
                self.assertFalse((ws / "shared/leak.py").exists())
                self.assertTrue((ws / "results/FINAL_VERIFIED_REPORT.md").is_file())

                ui = make_http_server(store=store, coordinator=coord, host="127.0.0.1", port=0)
                uport = ui.server_address[1]
                threading.Thread(target=ui.serve_forever, daemon=True).start()
                try:
                    with urlopen(f"http://127.0.0.1:{uport}/api/campaign/{cid}") as resp:
                        ui_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(ui_data["agent_models"]["explorer-2"], "glm-5.4-mock")
                    self.assertTrue(any(m["path"] == "memory/PRIMITIVES.md" for m in ui_data["structured_memory"]))
                    req = Request(
                        f"http://127.0.0.1:{uport}/api/campaign/{cid}/post",
                        data=json.dumps({"text": "@verifier Great audit!"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    self.assertTrue(json.loads(urlopen(req).read().decode("utf-8"))["ok"])
                finally:
                    ui.shutdown()
                    ui.server_close()
                store.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_anti_premature_surrender_gate(self) -> None:
        seen_lead_wakes: list[str] = []
        step_box = {"lead": 0}

        class AntiSurrenderHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                msgs = req.get("messages") or []
                sys_txt = str((msgs[0].get("content") if msgs else "") or "")
                last_user = str(next((m.get("content") for m in reversed(msgs) if m.get("role") == "user"), "") or "")
                if "You are `lead`" in sys_txt:
                    step_box["lead"] += 1
                    seen_lead_wakes.append(last_user)
                    if step_box["lead"] == 1:
                        tcs = [{"id": "w1", "name": "wait_for_agents", "arguments": {"summary": "Literature says hard, halting early"}}]
                    else:
                        tcs = [
                            {
                                "id": "sp1",
                                "name": "spawn_agent",
                                "arguments": {
                                    "name": "ortho-solver",
                                    "role_title": "Orthogonal Clean-Room Solver",
                                    "brief": "Solve the target strictly below the complexity bar.",
                                    "isolation": "clean_room",
                                },
                            },
                            {"id": "w2", "name": "wait_for_agents", "arguments": {"summary": "Launched orthogonal wave"}},
                        ]
                else:
                    tcs = [
                        {"id": "or1", "name": "verify_oracle", "arguments": {"witness": TEST_VALID_LWE_WITNESS}},
                        {"id": "pk1", "name": "park_and_wait", "arguments": {"summary": "Solved"}},
                    ]
                payload = _sse_chunks_for_reply(tool_calls=tcs, finish_reason="tool_calls")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), AntiSurrenderHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                store = TianwenStore(tdp / "anti_surrender.sqlite3")
                ch_big = {
                    "challenge_id": "anti_surrender_test",
                    "title": "Anti Premature Surrender Test",
                    "target_complexity_short": "< 2^14",
                    "oracle": dict(LWE_DEMO_CFG["oracle"]),
                    "specification_markdown": LWE_DEMO_CFG["specification_markdown"],
                    "team": {"orchestration": "lead", "max_model_calls": 200, "max_tool_calls": 400},
                }
                coord = TianwenCoordinator(
                    store=store,
                    llm_config={"endpoint": f"http://127.0.0.1:{port}/v1/chat/completions", "api_model": "mock-pro", "allow_empty_key": True, "http2": False, "stream": True},
                    api_key="",
                )
                cid = coord.create_campaign(challenge=ch_big, workspace_root=tdp / "camps")
                final = coord.run_campaign(cid, install_signal_handlers=False, log_fn=lambda *_: None)
                self.assertEqual(final["status"], "solved")
                self.assertGreaterEqual(len(seen_lead_wakes), 2)
                self.assertIn("PREMATURE HALT BLOCKED", seen_lead_wakes[1])
                self.assertIn("memory/GRAVEYARD.md", seen_lead_wakes[1])
                store.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_codebase_zero_legacy_remnants(self) -> None:
        """Guarantee zero v1–v3 static-roster roles, aliases, or legacy paths exist anywhere in engine/CLI/configs."""
        forbidden_tokens = (
            "SwarmStore",
            "ROLE_MISSIONS",
            "build_system_prompt",
            "role_overrides",
            "KNOWLEDGE_CARDS",
            "expand_roster",
            "steward/",
            "theorist_diff",
            "theorist_algebra",
            "theorist_mitm",
            "theorist_sat",
            "theorist_symm",
            "promoter_wakes",
            "breaker_wakes",
        )
        targets = [
            ROOT / "run_tianwen.py",
            *sorted((ROOT / "tianwen_agent").rglob("*.py")),
            *sorted((ROOT / "tianwen_agent" / "skills").rglob("*.md")),
            *sorted((ROOT / "configs" / "challenges").glob("*.json")),
            *sorted((ROOT / "configs" / "models").glob("*.json")),
            *sorted((ROOT / "configs" / "examples").glob("*.json")),
        ]
        for fp in targets:
            text = fp.read_text(encoding="utf-8")
            for tok in forbidden_tokens:
                self.assertNotIn(tok, text, f"Legacy token {tok!r} found in {fp.relative_to(ROOT)}")


if __name__ == "__main__":
    unittest.main()
