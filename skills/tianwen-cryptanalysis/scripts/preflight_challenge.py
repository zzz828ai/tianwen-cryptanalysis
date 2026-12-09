#!/usr/bin/env python3
"""Prove a challenge is solvable before spending any model budget.

A pinned oracle does not read your specification. It holds its own ground truth and
recomputes expected outputs from it. If your spec was written independently of the
oracle's internal key, agents will solve the wrong instance and every submission will be
rejected forever, with no error that explains why.

This script closes that gap with one cheap check: submit a known-good witness and confirm
the oracle accepts it. One oracle call, zero model calls, and it is the only thing that
proves a compiled challenge is solvable at all.

Usage:
    python preflight_challenge.py challenge.json --witness '{"key_hex":"a73d"}'
    python preflight_challenge.py challenge.json --witness-file witness.json
    python preflight_challenge.py challenge.json --stage 0 --witness '{"key_hex":"5a3c"}'
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parent.parent


def _find_repo_root(start: Path) -> Path:
    """Locate the package root that holds `vendor/tianwen-agent` (see tianwen_ctl)."""
    override = os.environ.get("TIANWEN_HOME")
    if override:
        return Path(override).expanduser().resolve()
    for candidate in [start, *start.parents]:
        if (candidate / "vendor" / "tianwen-agent" / "run_tianwen.py").is_file():
            return candidate
    return start.parents[2]


REPO_ROOT = _find_repo_root(SKILL_ROOT)
TIANWEN_ROOT = REPO_ROOT / "vendor" / "tianwen-agent"

if str(TIANWEN_ROOT) not in sys.path:
    sys.path.insert(0, str(TIANWEN_ROOT))


def load_witness(args: argparse.Namespace) -> dict[str, Any]:
    if args.witness:
        raw = args.witness
    elif args.witness_file:
        # utf-8-sig: witness files written by PowerShell/Notepad carry a BOM.
        raw = Path(args.witness_file).expanduser().read_text(encoding="utf-8-sig")
    else:
        raise SystemExit("provide --witness or --witness-file")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"witness is not valid JSON: {exc}")
    if not isinstance(parsed, dict):
        raise SystemExit("witness must be a JSON object")
    return parsed


def pick_parameters(challenge: dict[str, Any], stage: int | None) -> tuple[dict[str, Any], str]:
    """Return the oracle parameters to test against, and a label describing the target.

    A curriculum campaign verifies against a different parameter set per stage, so a
    witness valid for the warmup stage is expected to fail the final stage. Testing the
    wrong one produces a false alarm, so make the stage explicit.
    """
    base = dict((challenge.get("oracle") or {}).get("parameters") or {})
    stages = (challenge.get("curriculum") or {}).get("stages") or []
    if stage is None:
        if stages:
            label = "final target (default)"
        else:
            label = "oracle parameters"
        return base, label
    if not stages:
        raise SystemExit("challenge has no curriculum; omit --stage")
    if not 0 <= stage < len(stages):
        raise SystemExit(f"--stage must be between 0 and {len(stages) - 1}")
    stage_cfg = stages[stage]
    merged = dict(base)
    merged.update(stage_cfg.get("oracle_parameters") or {})
    return merged, f"curriculum stage {stage} ({stage_cfg.get('id')})"


def main() -> int:
    ap = argparse.ArgumentParser(description="Confirm a compiled challenge accepts a known-good witness.")
    ap.add_argument("challenge", help="compiled challenge config")
    ap.add_argument("--witness", default=None, help="known-good witness as JSON")
    ap.add_argument("--witness-file", default=None, help="path to a JSON file holding the witness")
    ap.add_argument("--stage", type=int, default=None, help="curriculum stage index to test against")
    ap.add_argument("--python", default=sys.executable, help="interpreter used to run the oracle")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    path = Path(args.challenge).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"challenge not found: {path}")
    challenge = json.loads(path.read_text(encoding="utf-8-sig"))
    witness = load_witness(args)

    oracle_cfg = dict(challenge.get("oracle") or {})
    if not oracle_cfg.get("script_path"):
        raise SystemExit("challenge has no oracle.script_path")

    script = Path(str(oracle_cfg["script_path"])).expanduser()
    if not script.is_file():
        script = (TIANWEN_ROOT / str(oracle_cfg["script_path"])).resolve()
    if not script.is_file():
        raise SystemExit(f"oracle script not found: {oracle_cfg['script_path']}")

    params, label = pick_parameters(challenge, args.stage)

    try:
        from tianwen_agent.oracle import PinnedOracle  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise SystemExit(f"cannot import tianwen_agent.oracle from {TIANWEN_ROOT}: {exc}")

    try:
        oracle = PinnedOracle(
            {**oracle_cfg, "script_path": str(script)}, python_exe=args.python
        )
        # The oracle is constructed with the challenge's base parameters. For a
        # curriculum stage the effective parameters differ, so pass them as an override —
        # PinnedOracle merges overrides on top of its own copy at evaluation time.
        overrides = None
        if params != dict((challenge.get("oracle") or {}).get("parameters") or {}):
            overrides = params
        result = oracle.evaluate(witness, parameters_override=overrides)
    except Exception as exc:
        raise SystemExit(f"oracle raised {type(exc).__name__}: {exc}")

    passed = result.get("passed") is True
    payload = {
        "solvable": passed,
        "target": label,
        "parameters": params,
        "witness": witness,
        "oracle": {
            "script": str(script),
            "sha256": result.get("oracle_sha256", "")[:16],
            "elapsed_sec": result.get("elapsed_sec"),
        },
        "verdict": "accepted" if passed else "rejected",
        "mismatches": result.get("mismatches") or [],
        "raw": result,
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"challenge : {path.name}")
        print(f"target    : {label}")
        print(f"params    : {json.dumps(params, ensure_ascii=False)}")
        print(f"oracle    : {script.name} sha256={payload['oracle']['sha256']}...")
        print(f"witness   : {json.dumps(witness, ensure_ascii=False)}")
        if passed:
            print("\nRESULT: ACCEPTED — the challenge is solvable at this target")
            print("The specification and oracle agree. Safe to launch a campaign.")
        else:
            print("\nRESULT: REJECTED — do NOT launch yet")
            print(f"mismatches: {payload['mismatches']}")
            print("\nMost likely causes:")
            print("  1. The witness belongs to a different stage or parameter set (try --stage).")
            print("  2. The specification's test vectors disagree with the oracle's ground truth.")
            print("  3. The witness encoding does not match what the oracle parses.")

    return 0 if passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
