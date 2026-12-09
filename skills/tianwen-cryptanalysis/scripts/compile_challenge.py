#!/usr/bin/env python3
"""Compile a draft challenge spec into a Tianwen-Agent challenge config.

The vendored Tianwen-Agent pins every target oracle by SHA-256 and refuses to run
when the digest does not match. Hand-writing that digest is the single most common
way to produce a campaign that dies at startup, so this script computes it for you,
fills in the defaults Tianwen expects, and (optionally) proves the oracle actually
rejects an empty witness before you spend a single model call.

Usage:
    python compile_challenge.py draft.json -o challenge.json
    python compile_challenge.py draft.json -o challenge.json --verify-oracle
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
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

REQUIRED_TOP = ("challenge_id", "title", "oracle", "specification_markdown")
REQUIRED_ORACLE = ("script_path", "parameters", "witness_schema")

# Tianwen's safe-by-default team block. Anything the operator omits inherits these,
# so a draft stays short and only states what it genuinely overrides.
TEAM_DEFAULTS: dict[str, Any] = {
    "orchestration": "lead",
    # Empty means "use the model profile's default". Naming a concrete alias here
    # would silently tie every compiled challenge to one provider's model catalog.
    "lead_model": "",
    "lead_max_turns_per_wake": 12,
    "lead_max_empty_wakes": 2,
    "max_active_subagents": 5,
    "parallel": 3,
    "max_model_calls": 60,
    "max_tool_calls": 200,
    "max_wall_seconds": 1800,
    "phase1_quiet_initial_wake": True,
    "enable_shell": False,
    "enable_web_search": False,
}

COMPUTE_DEFAULTS: dict[str, Any] = {
    "local": {
        "description": "Local control plane; opt in to shell execution explicitly.",
        "max_threads_hint": 2,
        "max_shell_rss_gb": 4,
        "max_concurrent_solvers": 2,
    },
    "remote_nodes": [],
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


def resolve_oracle_script(raw: str, search_roots: list[Path]) -> Path | None:
    """Resolve an oracle path the same way Tianwen does: absolute, or relative to a root."""
    p = Path(raw).expanduser()
    if p.is_file():
        return p.resolve()
    for root in search_roots:
        cand = (root / raw).resolve()
        if cand.is_file():
            return cand
    return None


def validate(spec: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for key in REQUIRED_TOP:
        if key not in spec:
            problems.append(f"missing required top-level field: {key}")
    oracle = spec.get("oracle") or {}
    if not isinstance(oracle, dict):
        problems.append("`oracle` must be an object")
    else:
        for key in REQUIRED_ORACLE:
            if key not in oracle:
                problems.append(f"missing required oracle field: oracle.{key}")
        if not isinstance(oracle.get("witness_schema"), dict):
            problems.append("oracle.witness_schema must be an object describing accepted witnesses")
        if not isinstance(oracle.get("parameters"), dict):
            problems.append("oracle.parameters must be an object passed verbatim to the oracle")

    cur = spec.get("curriculum")
    if cur is not None:
        if not isinstance(cur, dict) or not isinstance(cur.get("stages"), list):
            problems.append("curriculum must be an object with a `stages` list")
        else:
            finals = [s for s in cur["stages"] if isinstance(s, dict) and s.get("is_final")]
            if cur.get("enabled") and len(finals) != 1:
                problems.append(
                    f"curriculum.enabled requires exactly one stage with is_final:true (found {len(finals)})"
                )
            for i, stage in enumerate(cur["stages"]):
                if not isinstance(stage, dict):
                    problems.append(f"curriculum.stages[{i}] must be an object")
                    continue
                for key in ("id", "label", "oracle_parameters"):
                    if key not in stage:
                        problems.append(f"curriculum.stages[{i}] missing {key}")

    if not str(spec.get("specification_markdown") or "").strip():
        problems.append("specification_markdown is empty; specialists receive it as shared/CHALLENGE.md")

    return problems


def reject_selftest(oracle_script: Path, parameters: dict[str, Any], python_exe: str) -> tuple[bool, str]:
    """An oracle that passes an empty witness certifies nothing.

    Run the script through Tianwen's own PinnedOracle so the check exercises the exact
    wire protocol a real campaign uses (`/input/spec.json` plus its redirect shim).
    Falling back to a plain subprocess call would silently disagree with production.
    """
    vendor_root = REPO_ROOT / "vendor" / "tianwen-agent"
    if str(vendor_root) not in sys.path:
        sys.path.insert(0, str(vendor_root))
    try:
        from tianwen_agent.oracle import PinnedOracle  # type: ignore
    except Exception as exc:
        return False, f"cannot import tianwen_agent.oracle from {vendor_root}: {exc}"

    try:
        oracle = PinnedOracle(
            {"script_path": str(oracle_script), "parameters": parameters, "sha256": ""},
            python_exe=python_exe,
        )
        res = oracle.evaluate({})
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"

    if res.get("passed") is not False:
        return False, "oracle accepted an EMPTY witness — it will certify fabricated results"
    if not res.get("mismatches"):
        return False, "oracle rejected the empty witness but reported no mismatches (Tianwen needs them)"
    return True, f"oracle correctly rejects an empty witness ({res.get('mismatches')})"


def main() -> int:
    ap = argparse.ArgumentParser(description="Compile and validate a Tianwen-Agent challenge config.")
    ap.add_argument("draft", help="draft challenge spec (JSON)")
    ap.add_argument("-o", "--output", required=True, help="path for the compiled challenge config")
    ap.add_argument(
        "--oracle-root",
        action="append",
        default=[],
        help="extra directory to resolve oracle.script_path against (repeatable)",
    )
    ap.add_argument("--python", default=sys.executable, help="interpreter used to selftest the oracle")
    ap.add_argument("--verify-oracle", action="store_true", help="run the oracle once to prove it rejects empty witnesses")
    ap.add_argument(
        "--allow-existing-digest",
        action="store_true",
        help="keep a pre-existing oracle.sha256 instead of recomputing (not recommended)",
    )
    args = ap.parse_args()

    draft_path = Path(args.draft).expanduser().resolve()
    if not draft_path.is_file():
        return fail(f"draft not found: {draft_path}")
    try:
        # utf-8-sig: drafts produced by a Windows editor carry a BOM.
        spec = json.loads(draft_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        return fail(f"draft is not valid JSON: {exc}")
    if not isinstance(spec, dict):
        return fail("draft must be a JSON object")

    problems = validate(spec)
    if problems:
        print("The draft is not runnable yet:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1

    repo_root = REPO_ROOT
    search_roots = [repo_root / "vendor" / "tianwen-agent", repo_root, draft_path.parent]
    search_roots += [Path(r).expanduser().resolve() for r in args.oracle_root]

    oracle = dict(spec["oracle"])
    script = resolve_oracle_script(str(oracle["script_path"]), search_roots)
    if script is None:
        return fail(
            f"oracle script not found: {oracle['script_path']}\n"
            f"  searched: {', '.join(str(r) for r in search_roots)}"
        )

    digest = sha256_file(script)
    pinned = str(oracle.get("sha256") or "").strip().lower()
    if pinned and pinned != digest:
        if not args.allow_existing_digest:
            print(
                f"note: oracle.sha256 {pinned[:12]}... was stale; replaced with {digest[:12]}...",
                file=sys.stderr,
            )
        else:
            print(
                f"warning: oracle.sha256 is stale ({pinned[:12]}... != {digest[:12]}...) "
                "and --allow-existing-digest was set; Tianwen will refuse to start",
                file=sys.stderr,
            )
            digest = pinned
    oracle["sha256"] = digest
    # Store the path relative to the Tianwen repo root so the config stays portable.
    try:
        oracle["script_path"] = script.relative_to(repo_root / "vendor" / "tianwen-agent").as_posix()
    except ValueError:
        oracle["script_path"] = script.as_posix()
    spec["oracle"] = oracle

    team = dict(TEAM_DEFAULTS)
    team.update(spec.get("team") or {})
    spec["team"] = team

    compute = spec.get("compute")
    if not isinstance(compute, dict) or not compute:
        spec["compute"] = json.loads(json.dumps(COMPUTE_DEFAULTS))
    else:
        merged = json.loads(json.dumps(COMPUTE_DEFAULTS))
        merged.update(compute)
        spec["compute"] = merged

    if args.verify_oracle:
        ok, detail = reject_selftest(script, oracle.get("parameters") or {}, args.python)
        if not ok:
            return fail(f"oracle selftest failed: {detail}")
        print(f"oracle selftest: {detail}")

    out_path = Path(args.output).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"wrote {out_path}")
    print(f"  challenge_id : {spec['challenge_id']}")
    print(f"  oracle       : {spec['oracle']['script_path']}  sha256={digest[:16]}...")
    print(f"  budget       : {team['max_model_calls']} model calls / {team['max_tool_calls']} tool calls / {team['max_wall_seconds']}s")
    print(f"  shell/web    : shell={team['enable_shell']} web={team['enable_web_search']}")
    stages = (spec.get("curriculum") or {}).get("stages") or []
    if stages:
        print(f"  curriculum   : " + " -> ".join(str(s.get("id")) for s in stages))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
