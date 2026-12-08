"""SHA-256 pinned deterministic target_oracle runner (<5ms, zero LLM cost)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


_RUNNER_SHIM = r"""
import builtins, json, runpy, sys

spec_path = sys.argv[1]
oracle_path = sys.argv[2]
_real_open = builtins.open

def _patched_open(file, *args, **kwargs):
    if str(file) == "/input/spec.json":
        return _real_open(spec_path, *args, **kwargs)
    return _real_open(file, *args, **kwargs)

builtins.open = _patched_open
runpy.run_path(oracle_path, run_name="__main__")
"""


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_REPO_ROOT = Path(__file__).resolve().parent.parent


class PinnedOracle:
    """Executes an immutable SHA-256 pinned standalone target_oracle script."""

    def __init__(self, oracle_cfg: dict[str, Any], *, python_exe: str | None = None) -> None:
        raw_script = Path(oracle_cfg["script_path"]).expanduser()
        if not raw_script.is_absolute() and not raw_script.is_file():
            cand = _REPO_ROOT / raw_script
            if cand.is_file():
                raw_script = cand
        self.script_path = raw_script.resolve()
        self.expected_sha256 = str(oracle_cfg.get("sha256") or "").strip().lower()
        self.parameters = dict(oracle_cfg.get("parameters") or {})
        self.python_exe = python_exe or sys.executable
        self.verify_integrity()

    def verify_integrity(self) -> str:
        if not self.script_path.is_file():
            raise FileNotFoundError(f"Pinned oracle script missing: {self.script_path}")
        actual = sha256_file(self.script_path)
        if self.expected_sha256 and actual != self.expected_sha256:
            raise ValueError(
                f"Pinned oracle SHA-256 mismatch for {self.script_path}: "
                f"expected {self.expected_sha256}, got {actual}"
            )
        return actual

    def evaluate(
        self,
        witness: dict[str, Any],
        *,
        parameters_override: dict[str, Any] | None = None,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        actual_sha = self.verify_integrity()
        merged_params = dict(self.parameters)
        if parameters_override:
            merged_params.update(parameters_override)
        payload = {
            "target": {"parameters": merged_params},
            "execution_output": witness,
        }
        with tempfile.TemporaryDirectory(prefix="tianwen_oracle_") as td:
            spec_file = Path(td) / "spec.json"
            spec_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            proc = subprocess.run(
                [self.python_exe, "-c", _RUNNER_SHIM, str(spec_file), str(self.script_path)],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        elapsed = round(time.monotonic() - t0, 4)
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            return {
                "passed": False,
                "mismatches": [f"oracle_exit_{proc.returncode}"],
                "stderr": stderr[:1000],
                "oracle_sha256": actual_sha,
                "elapsed_sec": elapsed,
            }
        # Extract trailing JSON object cleanly
        parsed = None
        for line in reversed(stdout.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    break
                except json.JSONDecodeError:
                    pass
        if parsed is None:
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                return {
                    "passed": False,
                    "mismatches": ["oracle_invalid_json_output"],
                    "stdout": stdout[:1000],
                    "oracle_sha256": actual_sha,
                    "elapsed_sec": elapsed,
                }
        parsed["oracle_sha256"] = actual_sha
        parsed["elapsed_sec"] = elapsed
        return parsed
