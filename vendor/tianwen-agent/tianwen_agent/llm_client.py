"""Pooled OpenAI-compatible streaming HTTP client for multi-provider reasoning models.

Key transport guarantees:
- Persistent pooled httpx.Client with http2=False by default so each parallel worker
  uses an isolated HTTP/1.1 Keep-Alive socket (a proxy reset never kills sibling workers).
- Automatic system proxy detection via urllib.request.getproxies(), bypassed ONLY
  on loopback (127.0.0.1 / localhost / ::1) for local mock or self-hosted servers.
- Streaming SSE + tool_stream support so large C++/Python write_file tool calls stream live
  instead of buffering silently behind proxies.
- Preserved reasoning_content across multi-turn tool loops for high KV-cache hit rates.
- Honest call accounting: pre-send TLS / HTTP 429/503 retries are refunded; uncertain 5xx or
  mid-stream disconnects are logged transparently and retried only within budget.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import random
import ssl
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse
from urllib.request import getproxies

import httpx


RETRYABLE_HTTP_STATUS = frozenset({429, 503})
CONFIRMED_REJECTED_STATUS = frozenset({400, 401, 402, 403, 404, 413, 422, 429, 503})
VALID_REASONING_EFFORTS = frozenset({"low", "high", "max"})
_QUOTA_EXHAUSTED_MARKERS = (
    '"1310"',
    "'1310'",
    "code\":1310",
    "使用上限",
    "insufficient_quota",
    "insufficient_balance",
    "insufficient balance",
    "exceeded_current_quota",
    "quota exceeded",
    "quota_exceeded",
    "exceeded your current quota",
    "credit balance",
    "billing hard limit",
    "weekly limit",
    "monthly limit",
)


def is_quota_exhausted_response(status_code: int | None, body: str) -> bool:
    """Distinguish hard account/plan quota exhaustion from transient burst rate limits."""
    if status_code == 402:
        return True
    if status_code not in (400, 403, 429):
        return False
    low = (body or "").lower()
    return any(m in low for m in _QUOTA_EXHAUSTED_MARKERS)

_POOL_LOCK = threading.Lock()
_POOL: dict[tuple[str | None, bool, float], httpx.Client] = {}
_GATE_LOCK = threading.Lock()
_RATE_GATES: dict[tuple[str, int, float], "_EndpointRateGate"] = {}


def _sleep_cancellable(seconds: float, cancelled: Callable[[], bool]) -> bool:
    """Sleep up to `seconds` in short increments; return False if cancelled early."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if cancelled():
            return False
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return True
        time.sleep(min(0.25, rem))


class _EndpointRateGate:
    """Per-endpoint in-flight concurrency semaphore + pacing & shared 429 cooldown gate."""

    def __init__(self, *, max_in_flight: int = 0, min_interval_sec: float = 0.0) -> None:
        self.max_in_flight = max(0, int(max_in_flight))
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._sem = threading.BoundedSemaphore(self.max_in_flight) if self.max_in_flight > 0 else None
        self._pace_lock = threading.Lock()
        self._last_start = 0.0
        self._cooldown_until = 0.0

    def acquire(self, cancelled: Callable[[], bool]) -> bool:
        if self._sem is not None:
            while not self._sem.acquire(timeout=0.25):
                if cancelled():
                    return False
        try:
            while True:
                if cancelled():
                    self.release()
                    return False
                with self._pace_lock:
                    now = time.monotonic()
                    ready_at = max(self._cooldown_until, self._last_start + self.min_interval_sec)
                    wait_s = ready_at - now
                    if wait_s <= 0.0:
                        self._last_start = now
                        return True
                if not _sleep_cancellable(wait_s, cancelled):
                    self.release()
                    return False
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        if self._sem is not None:
            self._sem.release()

    def notify_rate_limited(self, cooldown_sec: float) -> None:
        with self._pace_lock:
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + max(0.0, float(cooldown_sec)))


def _get_rate_gate(endpoint: str, *, max_in_flight: int, min_interval_sec: float) -> _EndpointRateGate | None:
    if max_in_flight <= 0 and min_interval_sec <= 0.0:
        return None
    key = (endpoint, int(max_in_flight), round(float(min_interval_sec), 3))
    with _GATE_LOCK:
        gate = _RATE_GATES.get(key)
        if gate is None:
            gate = _EndpointRateGate(max_in_flight=max_in_flight, min_interval_sec=min_interval_sec)
            _RATE_GATES[key] = gate
        return gate


def normalize_reasoning_effort(effort: str | None) -> str | None:
    if not effort:
        return None
    e = str(effort).strip().lower()
    if e == "medium":
        return "high"
    if e in VALID_REASONING_EFFORTS:
        return e
    return "high"


_DIRECT_DOMESTIC_SUFFIXES = (
    "deepseek.com",
    "bigmodel.cn",
    "moonshot.cn",
    "modelarts-maas.com",
    "huaweicloud.com",
    "myhuaweicloud.com",
    "aliyuncs.com",
    "volces.com",
    "baidubce.com",
)


def resolve_proxy_for_endpoint(endpoint: str, *, use_proxy: bool | None = None) -> str | None:
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    if not host or host in ("127.0.0.1", "localhost", "::1"):
        return None
    if use_proxy is False:
        return None
    if use_proxy is None:
        if any(host == suf or host.endswith("." + suf) for suf in _DIRECT_DOMESTIC_SUFFIXES):
            return None
        no_proxy_raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
        for entry in (x.strip().lower().lstrip(".") for x in no_proxy_raw.split(",") if x.strip()):
            if entry == "*" or host == entry or host.endswith("." + entry):
                return None
    proxies = getproxies()
    raw = proxies.get(parsed.scheme) or proxies.get("https") or proxies.get("http") or proxies.get("all")
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    return raw


def get_httpx_client(
    endpoint: str,
    *,
    http2: bool = False,
    keepalive_expiry: float = 5.0,
    use_proxy: bool | None = None,
) -> httpx.Client:
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    proxy_url = None if is_loopback else resolve_proxy_for_endpoint(endpoint, use_proxy=use_proxy)
    use_h2 = bool(http2 and not is_loopback)
    key = (proxy_url, use_h2, float(keepalive_expiry))
    with _POOL_LOCK:
        client = _POOL.get(key)
        if client is None or client.is_closed:
            client = httpx.Client(
                http2=use_h2,
                proxy=proxy_url,
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=float(keepalive_expiry),
                ),
            )
            _POOL[key] = client
        return client


def reset_httpx_client(
    endpoint: str,
    *,
    http2: bool = False,
    keepalive_expiry: float = 5.0,
    use_proxy: bool | None = None,
) -> None:
    """Retire the pooled client key so next requests use fresh sockets without closing in-flight sibling streams."""
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    proxy_url = None if is_loopback else resolve_proxy_for_endpoint(endpoint, use_proxy=use_proxy)
    use_h2 = bool(http2 and not is_loopback)
    key = (proxy_url, use_h2, float(keepalive_expiry))
    with _POOL_LOCK:
        _POOL.pop(key, None)


def _is_pre_send_tls_error(exc: BaseException) -> bool:
    candidates: list[BaseException] = []
    seen: set[int] = set()
    stack: list[BaseException | None] = [exc]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        candidates.append(cur)
        for attr in ("__cause__", "__context__"):
            nxt = getattr(cur, attr, None)
            if isinstance(nxt, BaseException):
                stack.append(nxt)
    if any(isinstance(c, (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.WriteError)) for c in candidates):
        return False
    if not any(isinstance(c, ssl.SSLError) for c in candidates):
        return False
    pre_frames = {"do_handshake", "wrap_socket", "_tunnel", "start_tls", "_connect_via_proxy"}
    post_frames = {"_read_sse_lines", "iter_lines", "read", "readline", "sendall"}
    saw_pre = False
    for err in candidates:
        tb = err.__traceback__
        while tb is not None:
            fn = tb.tb_frame.f_code.co_name
            if fn in post_frames:
                return False
            if fn in pre_frames:
                saw_pre = True
            tb = tb.tb_next
    return saw_pre


@dataclass
class LLMResponse:
    message: dict[str, Any]
    finish_reason: str
    model: str
    http_version: str
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    elapsed_sec: float = 0.0
    raw_usage: dict[str, Any] = field(default_factory=dict)


class LLMTransportError(RuntimeError):
    def __init__(self, message: str, *, uncertain: bool = True, http_status: int | None = None) -> None:
        super().__init__(message)
        self.uncertain = uncertain
        self.http_status = http_status


class QuotaExhaustedError(LLMTransportError):
    """Raised immediately on hard upstream account/plan quota exhaustion (do not retry/drain queue)."""

    def __init__(self, message: str, *, http_status: int | None = 429) -> None:
        super().__init__(message, uncertain=False, http_status=http_status)


class OpenAIChatClient:
    """Direct OpenAI-compatible streaming chat completions client with audited retry hooks."""

    def __init__(self, config: dict[str, Any], *, api_key: str | None = None) -> None:
        self.config = dict(config)
        self.endpoint = str(self.config["endpoint"])
        self.model = str(self.config["api_model"])
        self._explicit_api_key = api_key

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key
        key_file = str(self.config.get("api_key_file") or "").strip()
        if key_file:
            kp = Path(key_file).expanduser()
            if kp.is_file():
                key = kp.read_text(encoding="utf-8").strip()
                if key:
                    return key
        env_name = str(self.config.get("api_key_env") or "")
        if not env_name:
            return ""
        key = os.environ.get(env_name, "").strip()
        if key:
            return key
        if not self.config.get("allow_empty_key", False):
            raise LLMTransportError(f"Missing API key in environment variable {env_name}", uncertain=False)
        return ""

    @staticmethod
    def _extract_usage(usage: dict[str, Any]) -> tuple[int, int, int, int]:
        prompt_t = int(usage.get("prompt_tokens") or 0)
        comp_t = int(usage.get("completion_tokens") or 0)
        p_det = usage.get("prompt_tokens_details") or {}
        c_det = usage.get("completion_tokens_details") or {}
        cached_t = int(
            p_det.get("cached_tokens")
            or usage.get("cached_tokens")
            or usage.get("prompt_cache_hit_tokens")
            or 0
        )
        reason_t = int(c_det.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0)
        return prompt_t, cached_t, comp_t, reason_t

    @staticmethod
    def _read_sse_lines(
        line_iter,
        *,
        call_deadline: float,
        cancelled: Callable[[], bool],
        fallback_model: str,
        max_bytes: int = 128_000_000,
    ) -> tuple[dict[str, Any], str, str, dict[str, Any]]:
        total_read = 0
        served_model = fallback_model
        finish_reason: str | None = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_map: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        saw_chunk = False
        saw_done = False
        chunks = 0

        try:
            for raw_line in line_iter:
                if cancelled():
                    raise LLMTransportError("Cancelled during streaming response", uncertain=True)
                if time.time() >= call_deadline:
                    raise LLMTransportError(
                        f"Streaming exceeded per-call deadline after {chunks} chunks / {total_read} bytes",
                        uncertain=True,
                    )
                if isinstance(raw_line, bytes):
                    total_read += len(raw_line)
                    line = raw_line.decode("utf-8", errors="replace").strip()
                else:
                    total_read += len(raw_line.encode("utf-8", errors="replace")) + 1
                    line = raw_line.strip()
                if total_read > max_bytes:
                    raise LLMTransportError(
                        f"Streaming response exceeded max_bytes ({total_read} > {max_bytes} after {chunks} chunks)",
                        uncertain=True,
                    )
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    saw_done = True
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                saw_chunk = True
                chunks += 1
                if chunk.get("model"):
                    served_model = str(chunk["model"])
                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                c0 = choices[0] or {}
                if c0.get("finish_reason") is not None:
                    finish_reason = str(c0["finish_reason"])
                delta = c0.get("delta") or {}
                if isinstance(delta.get("reasoning_content"), str):
                    reasoning_parts.append(delta["reasoning_content"])
                if isinstance(delta.get("content"), str):
                    content_parts.append(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx_raw = tc.get("index")
                    idx = int(idx_raw) if idx_raw is not None else max(0, len(tc_map) - 1)
                    slot = tc_map.setdefault(
                        idx,
                        {
                            "id": "",
                            "type": tc.get("type") or "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if tc.get("id"):
                        slot["id"] = str(tc["id"])
                    if tc.get("type"):
                        slot["type"] = str(tc["type"])
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += str(fn["arguments"])
        except (httpx.RemoteProtocolError, httpx.ReadError) as stream_exc:
            # Salvage completed SSE payload if finish_reason/[DONE] already arrived before trailing chunked EOF close
            tc_args_valid = True
            for slot in tc_map.values():
                raw_args = (slot.get("function") or {}).get("arguments") or ""
                if raw_args:
                    try:
                        json.loads(raw_args)
                    except json.JSONDecodeError:
                        tc_args_valid = False
                        break
            if not (saw_done or (finish_reason is not None and tc_args_valid)):
                setattr(stream_exc, "_saw_any_sse_chunk", saw_chunk)
                raise

        if not saw_chunk:
            raise LLMTransportError("Empty SSE stream received from upstream", uncertain=True)
        if not saw_done and finish_reason is None:
            raise LLMTransportError("Incomplete SSE stream closed before finish_reason or [DONE]", uncertain=True)

        msg: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if reasoning_parts:
            msg["reasoning_content"] = "".join(reasoning_parts)
        ordered_tcs = [tc_map[k] for k in sorted(tc_map)]
        if ordered_tcs:
            msg["tool_calls"] = ordered_tcs
        return msg, (finish_reason or "stop"), served_model, usage

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        reasoning_effort: str | None = None,
        tool_choice: str | None = None,
        max_tokens: int | None = None,
        cancelled: Callable[[], bool] = lambda: False,
        reserve_call: Callable[[], bool] | None = None,
        refund_call: Callable[[], None] | None = None,
        on_attempt_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> LLMResponse:
        """Execute one chat turn with audited retries and exact budget invariants."""
        api_key = self._resolve_api_key()
        use_stream = bool(self.config.get("stream", True))
        use_tool_stream = bool(use_stream and tools and self.config.get("tool_stream", True))
        use_http2 = bool(self.config.get("http2", False))
        use_proxy = self.config.get("use_proxy")
        if use_proxy is not None:
            use_proxy = bool(use_proxy)
        keepalive_expiry = float(self.config.get("keepalive_expiry_seconds", 5.0))
        timeout_sec = float(self.config.get("timeout_seconds", 480.0))
        idle_sec = float(self.config.get("stream_idle_timeout_seconds", 300.0))

        resolved_max_tokens = (
            max_tokens
            if max_tokens is not None
            else self.config.get("per_call_max_tokens", 128000)
        )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": float(self.config.get("temperature", 1.0)),
        }
        if resolved_max_tokens is not None and int(resolved_max_tokens) > 0:
            payload["max_tokens"] = int(resolved_max_tokens)
        if tools:
            payload["tools"] = tools
            if tool_choice:
                eff_tc = tool_choice
                if eff_tc == "required" and not bool(self.config.get("supports_tool_choice_required", True)):
                    eff_tc = "auto"
                payload["tool_choice"] = eff_tc
        thinking = self.config.get("thinking")
        if isinstance(thinking, dict) and thinking:
            payload["thinking"] = dict(thinking)
        eff = normalize_reasoning_effort(reasoning_effort or self.config.get("default_reasoning_effort"))
        if eff and bool(self.config.get("send_reasoning_effort", True)):
            payload["reasoning_effort"] = eff
        if use_stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            if use_tool_stream:
                payload["tool_stream"] = True

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json" if use_stream else "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        max_http_retries = int(self.config.get("retry_limit", 4))
        max_rl_retries = int(
            self.config.get(
                "rate_limit_retry_limit",
                max(max_http_retries, 12) if max_http_retries > 0 else 0,
            )
        )
        max_tls_retries = int(self.config.get("tls_retry_limit", 10))
        max_uncertain_retries = int(self.config.get("in_turn_transport_retry_limit", 2))
        max_in_flight = int(self.config.get("max_in_flight_requests", 0))
        min_interval_sec = float(self.config.get("min_request_interval_seconds", 0.0))
        rate_gate = _get_rate_gate(
            self.endpoint,
            max_in_flight=max_in_flight,
            min_interval_sec=min_interval_sec,
        )
        http_retries = 0
        rl_retries = 0
        tls_retries = 0
        uncertain_retries = 0

        while True:
            if cancelled():
                raise LLMTransportError("Cancelled before model call", uncertain=False)
            if rate_gate is not None:
                if not rate_gate.acquire(cancelled):
                    raise LLMTransportError("Cancelled while waiting for rate-limit slot", uncertain=False)
            try:
                if cancelled():
                    raise LLMTransportError("Cancelled before model call", uncertain=False)
                if reserve_call is not None and not reserve_call():
                    raise LLMTransportError("Campaign model call budget exhausted or paused", uncertain=False)

                t0 = time.monotonic()
                call_deadline = time.time() + timeout_sec
                client = get_httpx_client(self.endpoint, http2=use_http2, keepalive_expiry=keepalive_expiry, use_proxy=use_proxy)
                h_timeout = httpx.Timeout(
                    connect=30.0,
                    read=min(idle_sec, timeout_sec) if use_stream else timeout_sec,
                    write=60.0,
                    pool=30.0,
                )

                http_status: int | None = None
                http_body = ""
                transport_exc: BaseException | None = None
                http_ver = "HTTP/1.1"

                try:
                    with client.stream("POST", self.endpoint, content=body_bytes, headers=headers, timeout=h_timeout) as resp:
                        http_status = resp.status_code
                        http_ver = getattr(resp, "http_version", "HTTP/1.1")
                        if http_status >= 400:
                            http_body = resp.read()[:4096].decode("utf-8", errors="replace")
                        else:
                            ctype = (resp.headers.get("content-type") or "").lower()
                            if use_stream and "text/event-stream" in ctype:
                                cfg_max_bytes = self.config.get("stream_max_bytes")
                                stream_max_bytes = (
                                    int(cfg_max_bytes)
                                    if cfg_max_bytes is not None and int(cfg_max_bytes) > 0
                                    else max(128_000_000, int(resolved_max_tokens or 128000) * 1024)
                                )
                                msg, finish_reason, served_model, usage = self._read_sse_lines(
                                    resp.iter_lines(),
                                    call_deadline=call_deadline,
                                    cancelled=cancelled,
                                    fallback_model=self.model,
                                    max_bytes=stream_max_bytes,
                                )
                            else:
                                raw = json.loads(resp.read().decode("utf-8"))
                                served_model = str(raw.get("model") or self.model)
                                usage = raw.get("usage") or {}
                                c0 = (raw.get("choices") or [{}])[0]
                                finish_reason = str(c0.get("finish_reason") or "stop")
                                msg = dict(c0.get("message") or {"role": "assistant", "content": ""})
                            elapsed = time.monotonic() - t0
                            pt, ct, cpt, rt = self._extract_usage(usage)
                            if on_attempt_result:
                                on_attempt_result(
                                    {
                                        "status": "ok",
                                        "model": served_model,
                                        "reasoning_effort": eff or "",
                                        "http_version": http_ver,
                                        "prompt_tokens": pt,
                                        "cached_tokens": ct,
                                        "completion_tokens": cpt,
                                        "reasoning_tokens": rt,
                                        "finish_reason": finish_reason,
                                        "elapsed_sec": elapsed,
                                        "error": "",
                                    }
                                )
                            return LLMResponse(
                                message=msg,
                                finish_reason=finish_reason,
                                model=served_model,
                                http_version=http_ver,
                                prompt_tokens=pt,
                                cached_tokens=ct,
                                completion_tokens=cpt,
                                reasoning_tokens=rt,
                                elapsed_sec=elapsed,
                                raw_usage=usage,
                            )
                except LLMTransportError as exc:
                    transport_exc = exc
                except (httpx.HTTPError, OSError, TimeoutError) as exc:
                    transport_exc = exc
            finally:
                if rate_gate is not None:
                    rate_gate.release()

            elapsed = time.monotonic() - t0

            # Handle HTTP 4xx/5xx error responses
            if http_status is not None and http_status >= 400:
                if http_status in CONFIRMED_REJECTED_STATUS:
                    if refund_call is not None:
                        refund_call()
                    if on_attempt_result:
                        on_attempt_result(
                            {
                                "status": "rejected",
                                "model": self.model,
                                "reasoning_effort": eff or "",
                                "http_version": http_ver,
                                "elapsed_sec": elapsed,
                                "error": f"HTTP {http_status}: {http_body[:400]}",
                            }
                        )
                    if is_quota_exhausted_response(http_status, http_body):
                        raise QuotaExhaustedError(
                            f"Upstream HTTP {http_status}: {http_body[:400]}",
                            http_status=http_status,
                        )
                    if http_status == 429 and rl_retries < max_rl_retries:
                        backoff = min(2.0 * (1.6 ** rl_retries), 30.0) + random.uniform(0.3, 1.5)
                        if rate_gate is not None:
                            rate_gate.notify_rate_limited(min(backoff * 0.5, 8.0))
                        rl_retries += 1
                        if not _sleep_cancellable(backoff, cancelled):
                            raise LLMTransportError("Cancelled during 429 backoff", uncertain=False, http_status=429)
                        continue
                    if http_status in RETRYABLE_HTTP_STATUS and http_status != 429 and http_retries < max_http_retries:
                        backoff = min(1.5 * (2 ** http_retries), 15.0)
                        http_retries += 1
                        if not _sleep_cancellable(backoff, cancelled):
                            raise LLMTransportError("Cancelled during HTTP retry backoff", uncertain=False, http_status=http_status)
                        continue
                    raise LLMTransportError(f"Upstream HTTP {http_status}: {http_body[:400]}", uncertain=False, http_status=http_status)

                # Uncertain upstream 500/502/504: DO NOT refund, log honestly, retry within budget
                reset_httpx_client(self.endpoint, http2=use_http2, keepalive_expiry=keepalive_expiry, use_proxy=use_proxy)
                if on_attempt_result:
                    on_attempt_result(
                        {
                            "status": "uncertain",
                            "model": self.model,
                            "reasoning_effort": eff or "",
                            "http_version": http_ver,
                            "elapsed_sec": elapsed,
                            "error": f"HTTP {http_status}: {http_body[:400]}",
                        }
                    )
                if uncertain_retries < max_uncertain_retries and not cancelled():
                    uncertain_retries += 1
                    time.sleep(min(3.0 * uncertain_retries, 10.0))
                    continue
                raise LLMTransportError(f"Upstream HTTP {http_status}: {http_body[:400]}", uncertain=True, http_status=http_status)

            # Handle network / TLS / SSE exceptions
            assert transport_exc is not None
            reset_httpx_client(self.endpoint, http2=use_http2, keepalive_expiry=keepalive_expiry, use_proxy=use_proxy)
            zero_sse_chunks = getattr(transport_exc, "_saw_any_sse_chunk", None) is False
            if _is_pre_send_tls_error(transport_exc) or zero_sse_chunks:
                if refund_call is not None:
                    refund_call()
                if on_attempt_result:
                    on_attempt_result(
                        {
                            "status": "rejected",
                            "model": self.model,
                            "reasoning_effort": eff or "",
                            "http_version": http_ver,
                            "elapsed_sec": elapsed,
                            "error": f"Pre-response disconnect/TLS error: {type(transport_exc).__name__}: {transport_exc}",
                        }
                    )
                if tls_retries < max_tls_retries and not cancelled():
                    tls_retries += 1
                    time.sleep(min(1.0 * tls_retries, 8.0))
                    continue
                raise LLMTransportError(f"Pre-response disconnect/TLS error after retries: {transport_exc}", uncertain=False)

            # Mid-stream / read / disconnect error: honest uncertain ledger entry
            if on_attempt_result:
                on_attempt_result(
                    {
                        "status": "uncertain",
                        "model": self.model,
                        "reasoning_effort": eff or "",
                        "http_version": http_ver,
                        "elapsed_sec": elapsed,
                        "error": f"{type(transport_exc).__name__}: {transport_exc}",
                    }
                )
            if uncertain_retries < max_uncertain_retries and not cancelled():
                uncertain_retries += 1
                time.sleep(min(2.5 * uncertain_retries, 10.0))
                continue
            raise LLMTransportError(f"{type(transport_exc).__name__}: {transport_exc}", uncertain=True)


def describe_available_models(base_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a clean, credential-free catalog of selectable models for `@lead`."""
    catalog: list[dict[str, Any]] = []
    seen_aliases: set[str] = set()
    default_model = str(base_config.get("api_model") or "")
    default_ep = str(base_config.get("endpoint") or "")

    models_cfg = base_config.get("models")
    if isinstance(models_cfg, dict) and models_cfg:
        for alias, raw_spec in models_cfg.items():
            if not isinstance(raw_spec, dict) or not alias:
                continue
            ep = str(raw_spec.get("endpoint") or default_ep)
            host = urlparse(ep).netloc or ep
            api_mdl = str(raw_spec.get("api_model") or default_model)
            note = str(raw_spec.get("description") or "").strip()
            catalog.append(
                {
                    "alias": str(alias),
                    "api_model": api_mdl,
                    "provider_host": host,
                    "is_default": (api_mdl == default_model and ep == default_ep) and ("default" not in seen_aliases),
                    **({"description": note} if note else {}),
                }
            )
            seen_aliases.add(str(alias))

    if not catalog and default_model:
        catalog.append(
            {
                "alias": default_model,
                "api_model": default_model,
                "provider_host": urlparse(default_ep).netloc or default_ep,
                "is_default": True,
            }
        )
    return catalog


def build_model_clients(
    base_config: dict[str, Any],
    *,
    default_api_key: str | None = None,
) -> dict[str, OpenAIChatClient]:
    """Build pooled per-model LLM clients from the `models` catalog."""
    clients: dict[str, OpenAIChatClient] = {}
    models_cfg = base_config.get("models")
    if not isinstance(models_cfg, dict):
        return clients

    for alias, raw_spec in models_cfg.items():
        if not isinstance(raw_spec, dict) or not alias:
            continue
        merged = {k: v for k, v in base_config.items() if k != "models"}
        merged.update(raw_spec)
        merged.pop("description", None)
        uses_own_auth = any(
            k in raw_spec for k in ("api_key_env", "api_key_file", "allow_empty_key", "endpoint")
        )
        ov_key = None if uses_own_auth else default_api_key
        cli = OpenAIChatClient(merged, api_key=ov_key)
        clients[str(alias)] = cli
        if cli.model and cli.model not in clients:
            clients[cli.model] = cli
    return clients
