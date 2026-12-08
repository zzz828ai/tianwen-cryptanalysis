"""Compute-profile management: local RSS memory guardrail + sandboxed remote compute nodes.

Separates the lightweight local control plane (e.g. a 48 GB workstation running the
coordinator & quick probes, guarded by a real-time process-group RSS watchdog) from
high-memory / high-core remote compute servers (e.g. 40-core VAES/AVX-512 + 1 TiB RAM
nodes accessed via SSH in an isolated per-campaign scratch directory).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import threading
import time
from typing import Any


_REMOTE_FORBIDDEN_PATTERNS = [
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
    r"(?:^|[\s;|&])(?:ssh|scp|sftp)\b",
]
_REMOTE_FORBIDDEN_RE = re.compile("|".join(_REMOTE_FORBIDDEN_PATTERNS), re.IGNORECASE)
_ABS_PATH_RE = re.compile(r"(?:/Users/|/Volumes/|/home/|/root/|/etc/|/var/|/data/|/data2/|/scratch/|/tmp/|/mnt/|/opt/)[^\s'\"`;|&]+")


def _truncate_head_tail(text: str, max_chars: int = 14000) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2 - 60
    omitted = len(text) - 2 * half
    return f"{text[:half]}\n\n... [{omitted} chars omitted] ...\n\n{text[-half:]}"


def _collect_process_tree(root_pid: int) -> tuple[set[int], set[int], int]:
    """Return (pids, pgids, total_rss_kb) for `root_pid`, its process group, and all descendants.

    Crucial because utilities like GNU `timeout` call `setpgid(0, 0)`, moving child processes
    out of `root_pid`'s process group while remaining descendants under `ppid`.
    """
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid=,ppid=,pgid=,rss="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except Exception:
        return set(), set(), 0

    rows: list[tuple[int, int, int, int]] = []
    children_by_ppid: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            pid, ppid, pgid, rss = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            continue
        rows.append((pid, ppid, pgid, rss))
        children_by_ppid.setdefault(ppid, []).append(pid)

    target = int(root_pid)
    pids: set[int] = {target}
    # Include all processes sharing root_pid's pgid as initial seeds
    for pid, _ppid, pgid, _rss in rows:
        if pgid == target:
            pids.add(pid)
    # BFS over all recursive descendants (catches GNU `timeout` / subshells that call setpgid)
    queue = list(pids)
    while queue:
        cur = queue.pop()
        for child in children_by_ppid.get(cur, ()):
            if child not in pids:
                pids.add(child)
                queue.append(child)

    pgids: set[int] = {target}
    total_kb = 0
    for pid, _ppid, pgid, rss in rows:
        if pid in pids or pgid in pgids:
            pids.add(pid)
            pgids.add(pgid)
            total_kb += rss
    return pids, pgids, total_kb


def get_process_group_rss_kb(pgid: int) -> int:
    """Return total resident set size (KiB) of `pgid` and its entire descendant tree."""
    _pids, _pgids, total_kb = _collect_process_tree(pgid)
    return total_kb


def _drain_stream(stream, buf: list[str], max_bytes: int = 2_000_000) -> None:
    """Drain a subprocess pipe on a background thread without risking OOM on huge stdout."""
    collected = 0
    truncated_notice = False
    try:
        while True:
            chunk = stream.read(16384)
            if not chunk:
                break
            if collected < max_bytes:
                take = chunk[: max_bytes - collected]
                buf.append(take)
                collected += len(take)
            elif not truncated_notice:
                buf.append("\n... [stream output capped at 2MB] ...\n")
                truncated_notice = True
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def run_local_with_rss_guard(
    cmd: str,
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: int = 120,
    max_rss_gb: float = 8.0,
    poll_interval: float = 0.35,
    has_remote_nodes: bool = False,
) -> dict[str, Any]:
    """Execute a local shell command with BOTH wall-time timeout AND process-group RSS kill guard."""
    max_rss_kb = int(max(0.0, float(max_rss_gb)) * 1024 * 1024)
    t0 = time.monotonic()
    proc = subprocess.Popen(
        ["/bin/bash", "-c", cmd],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    oom_killed = False
    peak_rss_kb = 0

    def _kill_group() -> None:
        pids, pgids, _ = _collect_process_tree(proc.pid)
        for pg in sorted(pgids, reverse=True):
            if pg <= 1:
                continue
            try:
                os.killpg(pg, signal.SIGKILL)
            except OSError:
                pass
        for pid in sorted(pids, reverse=True):
            if pid <= 1:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            proc.kill()
        except OSError:
            pass

    try:
        while proc.poll() is None:
            now = time.monotonic()
            if max_rss_kb > 0:
                rss_kb = get_process_group_rss_kb(proc.pid)
                if rss_kb > peak_rss_kb:
                    peak_rss_kb = rss_kb
                if rss_kb > max_rss_kb:
                    oom_killed = True
                    _kill_group()
                    break
            if (now - t0) >= timeout_seconds:
                timed_out = True
                _kill_group()
                break
            time.sleep(poll_interval)
    finally:
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _kill_group()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        t_out.join(timeout=2)
        t_err.join(timeout=2)

    elapsed = round(time.monotonic() - t0, 3)
    stdout = _truncate_head_tail("".join(out_chunks), 14000)
    stderr = _truncate_head_tail("".join(err_chunks), 6000)
    peak_mb = round(peak_rss_kb / 1024.0, 1)

    res: dict[str, Any] = {
        "ok": (not timed_out) and (not oom_killed) and (proc.returncode == 0),
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "oom_killed": oom_killed,
        "peak_rss_mb": peak_mb,
        "elapsed_sec": elapsed,
        "stdout": stdout,
        "stderr": stderr,
    }
    if oom_killed:
        hint = (
            " Offload heavy multi-threaded C++/DP/MITM/SAT jobs to a remote compute node via `run_remote`!"
            if has_remote_nodes
            else " Use streaming/in-place pruning or cap threads to stay within the local RAM budget."
        )
        res["error"] = (
            f"Killed by local RSS memory guardrail: process group reached {peak_mb:.1f} MB "
            f"(limit = {max_rss_gb:g} GB on local control-plane host).{hint}"
        )
    return res


@dataclass
class RemoteNodeSpec:
    name: str
    ssh_host: str
    work_root: str
    arch: str = "x86_64"
    cpu: str = ""
    ram_gb: int = 128
    gpus: str = "none"
    compiler: str = "g++ -O3 -march=native -std=c++17 -pthread"
    python: str = "python3"
    python_libs: list[str] = field(default_factory=list)
    max_threads_per_job: int = 32
    max_rss_gb: float = 64.0
    max_timeout_seconds: int = 600
    disk_note: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RemoteNodeSpec":
        return cls(
            name=str(raw.get("name") or raw.get("ssh_host") or "remote").strip(),
            ssh_host=str(raw.get("ssh_host") or raw.get("name") or "").strip(),
            work_root=str(raw.get("work_root") or "/tmp/tianwen_compute").rstrip("/"),
            arch=str(raw.get("arch") or "x86_64"),
            cpu=str(raw.get("cpu") or ""),
            ram_gb=int(raw.get("ram_gb") or 128),
            gpus=str(raw.get("gpus") or "none"),
            compiler=str(raw.get("compiler") or "g++ -O3 -march=native -std=c++17 -pthread"),
            python=str(raw.get("python") or "python3"),
            python_libs=[str(x) for x in (raw.get("python_libs") or [])],
            max_threads_per_job=int(raw.get("max_threads_per_job") or 32),
            max_rss_gb=float(raw.get("max_rss_gb") or 64.0),
            max_timeout_seconds=int(raw.get("max_timeout_seconds") or 600),
            disk_note=str(raw.get("disk_note") or ""),
        )


def parse_remote_nodes(compute_cfg: dict[str, Any] | None) -> dict[str, RemoteNodeSpec]:
    nodes: dict[str, RemoteNodeSpec] = {}
    if not isinstance(compute_cfg, dict):
        return nodes
    for item in compute_cfg.get("remote_nodes") or []:
        if not isinstance(item, dict):
            continue
        spec = RemoteNodeSpec.from_dict(item)
        if spec.name and spec.ssh_host:
            nodes[spec.name] = spec
    return nodes


def format_compute_prompt_section(compute_cfg: dict[str, Any] | None) -> str:
    """Render an exact, zero-spoiler Hardware & Compute Resources block for specialist system prompts."""
    if not isinstance(compute_cfg, dict) or not compute_cfg:
        return ""
    local = compute_cfg.get("local") or {}
    nodes = list(parse_remote_nodes(compute_cfg).values())
    lines = ["## Hardware & Compute Profile (Configured by Operator)"]

    loc_desc = str(local.get("description") or "Local control-plane workstation")
    loc_rss = float(local.get("max_shell_rss_gb", 8.0))
    loc_thr = int(local.get("max_threads_hint", 4))
    lines.append(
        f"- **Local Control Plane (`run_shell`)**: {loc_desc}. "
        f"**STRICT HARD GUARDRAIL**: max `{loc_rss:g} GB` physical RAM per command (enforced by live RSS watchdog — "
        f"exceeding it kills the job immediately to protect the workstation!). Keep local jobs lightweight "
        f"(editing, quick Python scripts, `<= {loc_thr}` threads)."
    )

    for nd in nodes:
        libs = ", ".join(nd.python_libs) if nd.python_libs else "standard libs"
        lines.append(
            f"- **Remote High-Performance Node `{nd.name}` (`run_remote(node='{nd.name}', ...)`)**:\n"
            f"  - **Hardware**: `{nd.arch}` | {nd.cpu} | **`{nd.ram_gb} GB` RAM** | GPUs: `{nd.gpus}`.\n"
            f"  - **Toolchain**: `{nd.compiler}` | `{nd.python}` ({libs}).\n"
            f"  - **Per-Job Limits**: up to `{nd.max_threads_per_job}` threads, `{nd.max_rss_gb:g} GB` RSS guardrail, "
            f"up to `{nd.max_timeout_seconds}s` per call.\n"
            f"  - **Isolated Remote Sandbox**: automatically synced to `{nd.work_root}/<campaign_id>/` "
            f"(`TMPDIR` redirected inside sandbox automatically). "
            f"{nd.disk_note or 'Use `run_remote` for ALL heavy multi-threaded C++/DP/MITM/SAT/collision hunts!'}"
        )
    if nodes:
        lines.append(
            "- **How to use `run_remote`**: Write your C++/Python source locally in your owned directory, then call "
            "`run_remote(node='...', command='...', sync_paths=['shared', '<owned_dir>'], fetch_paths=[...])`. "
            "Each remote job already starts in its isolated campaign root—always use relative paths (`workers/<name>/...`), NEVER absolute wildcards like `work_root/*/...`! "
            "Always compile fresh binaries on the remote node, benchmark throughput on a `10–30s` micro-sample first before launching multi-minute searches (preventing blind timeouts), "
            "and pass concrete candidate witnesses back to local `verify_oracle`."
        )
    return "\n".join(lines)


class RemoteComputeExecutor:
    """Sandboxed SSH + rsync compute runner with remote RSS watchdog & zombie-free cleanup."""

    def __init__(
        self,
        *,
        campaign_id: str,
        workspace_dir: Path,
        nodes: dict[str, RemoteNodeSpec],
    ) -> None:
        self.campaign_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(campaign_id))
        self.workspace_dir = workspace_dir.resolve()
        self.nodes = dict(nodes)
        self._ssh_base = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ConnectionAttempts=3",
            "-o", "TCPKeepAlive=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=60",
            "-o", "ControlPath=/tmp/tw_ssh_%C",
        ]

    @staticmethod
    def _is_transient_ssh_error(rc: int, stderr: str) -> bool:
        if rc in (255, 12, 30, 35):  # SSH transport drop / rsync stream I/O error (even when stderr is empty)
            return True
        low = (stderr or "").lower()
        return any(
            tok in low
            for tok in (
                "connection closed",
                "connection reset",
                "connection refused",
                "broken pipe",
                "kex_exchange_identification",
                "timed out",
                "unexpectedly closed",
                "network is unreachable",
                "control socket",
                "mux_client",
            )
        )

    def _ssh_cmd_for_attempt(self, attempt: int) -> list[str]:
        """Return SSH base flags; bypass ControlMaster on final retry attempt in case mux socket wedged."""
        if attempt >= 2:
            return [
                *self._ssh_base,
                "-o", "ControlMaster=no",
                "-o", "ControlPath=none",
            ]
        return list(self._ssh_base)

    def _reset_ssh_mux(self, ssh_host: str) -> None:
        """Best-effort eviction of a stale/dead SSH ControlMaster socket before retrying."""
        if not ssh_host:
            return
        try:
            subprocess.run(
                ["ssh", "-O", "exit", "-o", "ControlPath=/tmp/tw_ssh_%C", ssh_host],
                capture_output=True,
                text=True,
                timeout=4,
            )
        except Exception:
            pass

    def _run_subprocess_with_ssh_retry(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        input_text: str | None = None,
        timeout: int = 30,
        retries: int = 3,
        backoff_base: float = 1.5,
        ssh_host: str | None = None,
    ) -> tuple[subprocess.CompletedProcess, int]:
        attempts = 0
        last_proc: subprocess.CompletedProcess | None = None
        for attempt in range(max(1, int(retries))):
            attempts = attempt
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            last_proc = proc
            if proc.returncode == 0:
                return proc, attempts
            if attempt + 1 < retries and self._is_transient_ssh_error(proc.returncode, proc.stderr or ""):
                if ssh_host:
                    self._reset_ssh_mux(ssh_host)
                time.sleep(backoff_base * (2 ** attempt))
                continue
            return proc, attempts
        assert last_proc is not None
        return last_proc, attempts

    def node_names(self) -> list[str]:
        return list(self.nodes.keys())

    def remote_workspace(self, node: RemoteNodeSpec) -> str:
        return f"{node.work_root}/{self.campaign_id}"

    @staticmethod
    def _validate_remote_command(cmd: str, remote_ws: str) -> str | None:
        if not cmd or not cmd.strip():
            return "Empty remote command"
        if _REMOTE_FORBIDDEN_RE.search(cmd):
            return "Blocked by zero-spoiler & credential sandbox guardrail on remote compute node."
        for abs_m in _ABS_PATH_RE.findall(cmd):
            if abs_m == remote_ws or abs_m.startswith(remote_ws + "/"):
                continue
            # Allow standard system tool paths like /usr/bin, /bin, /dev/null
            if abs_m.startswith(("/usr/", "/bin/", "/dev/")):
                continue
            return (
                f"Blocked by remote workspace sandbox: external absolute path '{abs_m}' is outside "
                f"remote campaign directory '{remote_ws}' (use relative paths or $TMPDIR)."
            )
        if re.search(r"(?:^|[\s/'\"])\.\./\.\.", cmd):
            return "Blocked by remote workspace sandbox: multi-level parent traversal '..' is not allowed."
        # Prevent detached nohup/& jobs from leaking zombies past the remote setsid EXIT cleanup trap
        if re.search(r"(?:^|[\s;(])nohup\b", cmd) and not re.search(r"\b(?:g?timeout)\b", cmd):
            return (
                "Blocked by remote process hygiene guardrail: detached `nohup` commands MUST be wrapped with "
                "`timeout <secs>` (or run in the foreground inside `run_remote`, which already manages timeouts and cleanup)."
            )
        return None

    def _sync_to_remote(self, node: RemoteNodeSpec, rel_paths: list[str]) -> tuple[bool, str]:
        remote_ws = self.remote_workspace(node)
        # Ensure remote directory + .tmp exist first (with transient SSH retry)
        mk, _ = self._run_subprocess_with_ssh_retry(
            [*self._ssh_base, node.ssh_host, f"mkdir -p {shlex.quote(remote_ws + '/.tmp')}"],
            timeout=20,
            retries=3,
            ssh_host=node.ssh_host,
        )
        if mk.returncode != 0:
            return False, f"Failed to initialize remote dir on {node.name}: {mk.stderr.strip()[:300]}"

        valid_rels: list[str] = []
        for rp in rel_paths:
            clean = str(rp or "").strip().strip("/")
            if not clean or clean == ".":
                continue
            p = (self.workspace_dir / clean).resolve()
            try:
                rel = p.relative_to(self.workspace_dir).as_posix()
            except ValueError:
                return False, f"sync_paths entry '{rp}' escapes local workspace"
            if p.exists():
                valid_rels.append(rel)

        if not valid_rels:
            return True, ""

        rsync_cmd = [
            "rsync",
            "-az",
            "--relative",
            "--include=*/",
            "--include=*.py",
            "--include=*.cpp",
            "--include=*.cc",
            "--include=*.c",
            "--include=*.hpp",
            "--include=*.h",
            "--include=*.inc",
            "--include=*.inl",
            "--include=*.cu",
            "--include=*.rs",
            "--include=*.sh",
            "--include=*.json",
            "--include=*.md",
            "--include=*.txt",
            "--include=*.csv",
            "--include=Makefile",
            "--include=CMakeLists.txt",
            "--exclude=*",
            "--max-size=20m",
            "-e", " ".join(self._ssh_base),
            *valid_rels,
            f"{node.ssh_host}:{remote_ws}/",
        ]
        proc, _ = self._run_subprocess_with_ssh_retry(
            rsync_cmd,
            cwd=str(self.workspace_dir),
            timeout=60,
            retries=3,
            ssh_host=node.ssh_host,
        )
        if proc.returncode != 0:
            return False, f"rsync upload to {node.name} failed: {proc.stderr.strip()[:300]}"
        return True, ""

    def _fetch_from_remote(
        self,
        node: RemoteNodeSpec,
        rel_paths: list[str],
        *,
        allowed_write_check,
    ) -> tuple[list[str], list[str]]:
        remote_ws = self.remote_workspace(node)
        fetched: list[str] = []
        errors: list[str] = []
        for rp in rel_paths:
            clean = str(rp or "").strip().lstrip("/")
            if not clean or ".." in Path(clean).parts:
                errors.append(f"Invalid fetch path: '{rp}'")
                continue
            local_target = (self.workspace_dir / clean).resolve()
            try:
                local_target.relative_to(self.workspace_dir)
                allowed_write_check(local_target)
            except Exception as exc:
                errors.append(f"Fetch denied for '{rp}': {exc}")
                continue
            local_target.parent.mkdir(parents=True, exist_ok=True)
            rsync_cmd = [
                "rsync",
                "-az",
                "--max-size=20m",
                "-e", " ".join(self._ssh_base),
                f"{node.ssh_host}:{remote_ws}/{clean}",
                str(local_target),
            ]
            proc, _ = self._run_subprocess_with_ssh_retry(rsync_cmd, timeout=45, retries=3, ssh_host=node.ssh_host)
            if proc.returncode == 0:
                fetched.append(clean)
            else:
                errors.append(f"Fetch '{clean}' failed: {proc.stderr.strip()[:200]}")
        return fetched, errors

    def run(
        self,
        *,
        node_name: str,
        command: str,
        cwd: str = ".",
        sync_paths: list[str] | None = None,
        fetch_paths: list[str] | None = None,
        timeout_seconds: int = 180,
        default_sync_paths: list[str] | None = None,
        allowed_write_check=None,
    ) -> dict[str, Any]:
        key = str(node_name or "").strip()
        if not key and len(self.nodes) == 1:
            key = next(iter(self.nodes.keys()))
        node = self.nodes.get(key)
        if node is None:
            return {
                "ok": False,
                "error": f"Unknown remote node '{node_name}'. Available nodes: {list(self.nodes.keys())}",
            }

        remote_ws = self.remote_workspace(node)
        err = self._validate_remote_command(command, remote_ws)
        if err:
            return {"ok": False, "error": err}

        rel_cwd = str(cwd or ".").strip().strip("/")
        if rel_cwd and ".." in Path(rel_cwd).parts:
            return {"ok": False, "error": f"Invalid remote cwd '{cwd}'"}
        remote_cwd = remote_ws if not rel_cwd or rel_cwd == "." else f"{remote_ws}/{rel_cwd}"

        # 1. Sync requested (or default) local workspace files into remote isolated sandbox
        to_sync = list(sync_paths) if sync_paths is not None else list(default_sync_paths or [])
        ok_sync, sync_err = self._sync_to_remote(node, to_sync)
        if not ok_sync:
            return {"ok": False, "error": sync_err}

        # 2. Execute remotely with TMPDIR inside sandbox, process-group RSS cap, and guaranteed cleanup trap
        timeout = max(5, min(int(node.max_timeout_seconds), int(timeout_seconds or 180)))
        max_rss_kb = int(max(1.0, float(node.max_rss_gb)) * 1024 * 1024)
        remote_script = (
            f"set -u\n"
            f"mkdir -p {shlex.quote(remote_cwd)} {shlex.quote(remote_ws + '/.tmp')}\n"
            f"cd {shlex.quote(remote_cwd)}\n"
            f"export TMPDIR={shlex.quote(remote_ws + '/.tmp')}\n"
            f"export PYTHONPATH={shlex.quote(remote_ws)}\n"
            f"export OMP_NUM_THREADS={int(node.max_threads_per_job)}\n"
            f"export PYTHONUNBUFFERED=1\n"
            f"setsid /bin/bash -c {shlex.quote(command)} &\n"
            f"CPID=$!\n"
            f"cleanup() {{ kill -9 -$CPID 2>/dev/null || kill -9 $CPID 2>/dev/null || true; }}\n"
            f"trap cleanup EXIT INT TERM HUP\n"
            f"START_S=$(date +%s)\n"
            f"PEAK_KB=0\n"
            f"KILLED_REASON=''\n"
            f"while kill -0 $CPID 2>/dev/null; do\n"
            f"  RSS_KB=$(ps -o rss= -s $CPID 2>/dev/null | awk '{{s+=$1}} END {{print s+0}}')\n"
            f"  if [ \"${{RSS_KB:-0}}\" -gt \"$PEAK_KB\" ]; then PEAK_KB=$RSS_KB; fi\n"
            f"  if [ \"${{RSS_KB:-0}}\" -gt {max_rss_kb} ]; then\n"
            f"    KILLED_REASON=\"REMOTE_OOM_KILLED:${{RSS_KB}}KB\"\n"
            f"    cleanup\n"
            f"    break\n"
            f"  fi\n"
            f"  NOW_S=$(date +%s)\n"
            f"  if [ $((NOW_S - START_S)) -ge {timeout} ]; then\n"
            f"    KILLED_REASON=\"REMOTE_TIMEOUT\"\n"
            f"    cleanup\n"
            f"    break\n"
            f"  fi\n"
            f"  sleep 1\n"
            f"done\n"
            f"wait $CPID 2>/dev/null\n"
            f"RC=$?\n"
            f"trap - EXIT INT TERM HUP\n"
            f"printf '\\n__TIANWEN_REMOTE_META__ rc=%s peak_kb=%s killed=%s\\n' \"$RC\" \"$PEAK_KB\" \"$KILLED_REASON\"\n"
            f"exit $RC\n"
        )

        t0 = time.monotonic()
        local_timed_out = False
        ssh_retries = 0
        stdout = ""
        stderr = ""
        rc = -1
        for attempt in range(3):
            attempt_t0 = time.monotonic()
            try:
                proc = subprocess.run(
                    [*self._ssh_cmd_for_attempt(attempt), node.ssh_host, "bash -s"],
                    input=remote_script,
                    capture_output=True,
                    text=True,
                    timeout=timeout + 25,
                )
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
                rc = proc.returncode
                # Retry on SSH transport drop before remote script emitted its meta footer:
                # Note ConnectionAttempts=3 * ConnectTimeout=10 can take ~30s with empty stdout/stderr,
                # so ALWAYS retry when stdout is empty (or elapsed < 65s) after resetting any stale mux socket!
                if (
                    rc == 255
                    and "__TIANWEN_REMOTE_META__" not in stdout
                    and self._is_transient_ssh_error(rc, stderr)
                    and ((not stdout.strip()) or (time.monotonic() - attempt_t0) < 65.0)
                    and attempt < 2
                ):
                    ssh_retries += 1
                    self._reset_ssh_mux(node.ssh_host)
                    time.sleep(2.0 * (2 ** attempt))
                    continue
                break
            except subprocess.TimeoutExpired as exc:
                local_timed_out = True
                stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
                stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
                rc = -9
                break

        elapsed = round(time.monotonic() - t0, 3)
        peak_rss_mb = 0.0
        killed_reason = ""
        meta_m = re.search(r"__TIANWEN_REMOTE_META__ rc=(-?\d+) peak_kb=(\d+) killed=(\S*)", stdout)
        if meta_m:
            rc = int(meta_m.group(1))
            peak_rss_mb = round(int(meta_m.group(2)) / 1024.0, 1)
            killed_reason = meta_m.group(3)
            stdout = stdout[: meta_m.start()].rstrip()

        oom_killed = killed_reason.startswith("REMOTE_OOM_KILLED")
        timed_out = local_timed_out or (killed_reason == "REMOTE_TIMEOUT")
        ssh_transport_err = (not meta_m) and (not timed_out) and self._is_transient_ssh_error(rc, stderr)

        # 3. Optional fetch of output files back into local owned_dir/shared
        fetched: list[str] = []
        fetch_errors: list[str] = []
        if fetch_paths and allowed_write_check is not None:
            fetched, fetch_errors = self._fetch_from_remote(
                node,
                list(fetch_paths),
                allowed_write_check=allowed_write_check,
            )

        res: dict[str, Any] = {
            "ok": (not timed_out) and (not oom_killed) and (not ssh_transport_err) and (rc == 0) and (not fetch_errors),
            "node": node.name,
            "remote_workspace": remote_ws,
            "exit_code": rc,
            "timed_out": timed_out,
            "oom_killed": oom_killed,
            "peak_rss_mb": peak_rss_mb,
            "elapsed_sec": elapsed,
            "ssh_retries": ssh_retries,
            "stdout": _truncate_head_tail(stdout, 14000),
            "stderr": _truncate_head_tail(stderr, 6000),
        }
        if fetched:
            res["fetched_files"] = fetched
        if fetch_errors:
            res["fetch_errors"] = fetch_errors
        if oom_killed:
            res["error"] = (
                f"Killed by remote RSS guardrail on {node.name}: process group reached {peak_rss_mb:.1f} MB "
                f"(limit = {node.max_rss_gb:g} GB)."
            )
        elif ssh_transport_err:
            err_detail = stderr.strip()[:240] or "empty stderr (SSH handshake/mux drop)"
            res["error"] = (
                f"Transient SSH transport drop on {node.name} (rc={rc}, retries={ssh_retries}): "
                f"{err_detail}"
            )
        return res
