#!/usr/bin/env python3
"""Operator control plane for Tianwen-Agent campaigns.

Tianwen-Agent ships a CLI, but driving it by hand means remembering venv layout,
which interpreter holds the scientific stack, where the SQLite ledger lives, and
how to override `worker_python` per platform. This script collapses that into a
handful of subcommands with machine-readable output, so an agent can run the whole
loop without guessing.

Subcommands:
    doctor              check interpreter, deps, oracle and model profile
    install             create the venv and install the vendored source
    run                 launch a campaign (foreground or detached)
    resume              continue a stopped campaign, optionally topping up budget
    status              read campaign progress from the SQLite ledger
    list                list every campaign in the ledger
    post                send operator guidance to a running campaign
    report              export a verification report (markdown or JSON)
    doctor-oracles      prove every bundled oracle rejects empty witnesses
    serve               start the local Web Console
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parent.parent


def _find_repo_root(start: Path) -> Path:
    """Locate the package root that holds `vendor/tianwen-agent`.

    The skill sits at <root>/skills/<name>/scripts, but it may also be installed
    flattened into a skills directory. Walking up avoids hard-coding a depth that
    breaks whenever the layout changes, and TIANWEN_HOME overrides it outright.
    """
    override = os.environ.get("TIANWEN_HOME")
    if override:
        return Path(override).expanduser().resolve()
    for candidate in [start, *start.parents]:
        if (candidate / "vendor" / "tianwen-agent" / "run_tianwen.py").is_file():
            return candidate
    return start.parents[2]


REPO_ROOT = _find_repo_root(SKILL_ROOT)
TIANWEN_ROOT = REPO_ROOT / "vendor" / "tianwen-agent"
VENV_DIR = TIANWEN_ROOT / ".venv"

# Reuse Tianwen's own pinned-oracle runner rather than reimplementing its wire
# protocol. The bundled oracles read `/input/spec.json` and rely on a shim that
# redirects that path, so any hand-rolled caller would diverge from a real run.
if str(TIANWEN_ROOT) not in sys.path:
    sys.path.insert(0, str(TIANWEN_ROOT))

try:
    from tianwen_agent.oracle import PinnedOracle  # type: ignore
except Exception:  # pragma: no cover - surfaced as a doctor check
    PinnedOracle = None  # type: ignore[assignment]


def venv_python() -> Path:
    """Return the interpreter inside the managed venv, whichever platform we are on."""
    if platform.system() == "Windows":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def data_dir(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    env = os.environ.get("TIANWEN_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return REPO_ROOT / "runs"


def ledger_path(override: str | None = None) -> Path:
    return data_dir(override) / "tianwen.sqlite3"


MODEL_CONFIG_ENV = "TIANWEN_MODEL_CONFIG"


def model_config_path(override: str | None = None) -> Path | None:
    """Resolve the model profile: explicit flag, then env. No implicit provider.

    The engine ships a GLM example, but the plugin deliberately does not fall back
    to it: every installer supplies their own OpenAI-compatible endpoint.
    """
    raw = (override or os.environ.get(MODEL_CONFIG_ENV) or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def read_model_config(override: str | None = None) -> tuple[Path, dict[str, Any]]:
    """Load and minimally validate a model profile before any campaign starts."""
    path = model_config_path(override)
    if path is None:
        raise FileNotFoundError("no model profile selected")
    if not path.is_file():
        raise FileNotFoundError(f"model profile not found: {path}")
    try:
        # utf-8-sig: a BOM from a Windows editor must not turn into a JSONDecodeError.
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"model profile is not valid JSON: {path}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ValueError(f"model profile must be a JSON object: {path}")
    for field in ("endpoint", "api_model"):
        if not str(cfg.get(field) or "").strip():
            raise ValueError(f"model profile is missing `{field}`: {path}")
    endpoint = str(cfg["endpoint"])
    if "your-provider.example" in endpoint or str(cfg["api_model"]) == "your-model-name":
        raise ValueError(f"model profile still contains template placeholders: {path}")
    return path, cfg


def require_model_config(override: str | None = None) -> tuple[Path, dict[str, Any]]:
    """Fail with operator-facing guidance instead of a traceback."""
    try:
        return read_model_config(override)
    except (OSError, ValueError) as exc:
        raise SystemExit(
            f"{exc}\n"
            "Create a model profile from skills/tianwen-cryptanalysis/assets/model.template.json, "
            f"then pass --model-config or export {MODEL_CONFIG_ENV}"
        ) from exc


def emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for key, val in payload.items():
        if isinstance(val, (dict, list)):
            print(f"{key}:")
            print(json.dumps(val, ensure_ascii=False, indent=2))
        else:
            print(f"{key}: {val}")


def require_venv() -> Path:
    py = venv_python()
    if not py.is_file():
        raise SystemExit(
            f"No managed environment found at {VENV_DIR}.\n"
            f"Run:  python {Path(__file__).name} install"
        )
    return py


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- doctor


def cmd_doctor(args: argparse.Namespace) -> int:
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []

    major, minor = sys.version_info[:2]
    checks.append(
        {
            "name": "python",
            "ok": (major, minor) >= (3, 10),
            "detail": f"{platform.python_version()} at {sys.executable}",
            "hint": "" if (major, minor) >= (3, 10) else "Tianwen-Agent requires Python 3.10+",
        }
    )

    checks.append(
        {
            "name": "vendored_source",
            "ok": (TIANWEN_ROOT / "run_tianwen.py").is_file(),
            "detail": str(TIANWEN_ROOT),
            "hint": "" if (TIANWEN_ROOT / "run_tianwen.py").is_file() else "vendor/tianwen-agent is missing",
        }
    )

    py = venv_python()
    venv_ok = py.is_file()
    deps_detail = "venv not created"
    if venv_ok:
        probe = subprocess.run(
            [str(py), "-c", "import tianwen_agent, httpx; print('ok')"],
            capture_output=True,
            text=True,
        )
        installed = probe.returncode == 0
        extra = subprocess.run(
            [str(py), "-c", "import numpy, scipy, z3, pysat; print('ok')"],
            capture_output=True,
            text=True,
        )
        deps_detail = (
            f"core={'ok' if installed else 'missing'} "
            f"scientific={'ok' if extra.returncode == 0 else 'missing'}"
        )
        checks.append(
            {
                "name": "environment",
                "ok": installed,
                "detail": f"{deps_detail} ({py})",
                "hint": "" if installed else "Run the install subcommand",
            }
        )
        if extra.returncode != 0:
            warnings.append(
                "Scientific stack (numpy/scipy/z3/pysat) is absent; install with `install --scientific` "
                "before running lattice or SAT-heavy targets."
            )
    else:
        checks.append(
            {
                "name": "environment",
                "ok": False,
                "detail": deps_detail,
                "hint": "Run the install subcommand",
            }
        )

    cxx = shutil.which("clang++") or shutil.which("g++") or shutil.which("c++")
    checks.append(
        {
            "name": "cxx_compiler",
            "ok": bool(cxx),
            "detail": cxx or "not found on PATH",
            "hint": "" if cxx else "Optional: needed only when a target compiles C/C++ solver code",
        }
    )
    if not cxx:
        warnings.append(
            "No C/C++ compiler on PATH. Pure-Python and SAT/SMT targets still run; "
            "compile-heavy searches (bitsliced AES, wide Keccak) will need one."
        )

    # Upstream intentionally executes shell commands and seeded solvers through
    # /bin/bash and POSIX process groups. Keep the source verbatim: surface the
    # platform constraint here instead of silently patching engine behaviour.
    bash = Path("/bin/bash")
    bash_ok = bash.is_file()
    checks.append(
        {
            "name": "posix_shell",
            "ok": bash_ok,
            "detail": str(bash) if bash_ok else "/bin/bash not available",
            "hint": "" if bash_ok else "Use Linux, macOS or WSL for --allow-shell, seeded solver gates and RSS-guarded execution",
        }
    )
    if not bash_ok:
        warnings.append(
            "Upstream shell execution, seeded solver gates and the RSS guard require /bin/bash. "
            "Default campaigns with shell disabled can still run; use Linux, macOS or WSL for those optional capabilities."
        )

    key_env = ""
    key_ok = False
    key_detail = "model profile unreadable"
    key_hint = "Fix the model profile first"
    try:
        cfg_path, model_cfg = read_model_config(getattr(args, "model_config", None))
        key_env = str(model_cfg.get("api_key_env") or "").strip()
        key_file = str(model_cfg.get("api_key_file") or "").strip()
        allow_empty = bool(model_cfg.get("allow_empty_key"))
        key_set = bool(key_env and (os.environ.get(key_env) or "").strip())
        file_ok = False
        file_path = None
        if key_file:
            file_path = Path(key_file).expanduser()
            if not file_path.is_absolute():
                # Upstream resolves relative key files from the engine directory.
                file_path = TIANWEN_ROOT / file_path
            try:
                file_ok = file_path.is_file() and bool(
                    # utf-8-sig: a BOM'd key file would otherwise leak \ufeff into the
                    # Authorization header and fail with an opaque 401.
                    file_path.read_text(encoding="utf-8-sig").strip()
                )
            except OSError:
                file_ok = False
        checks.append(
            {
                "name": "model_config",
                "ok": True,
                "detail": (
                    f"{model_cfg.get('api_model')} @ {model_cfg.get('endpoint')} "
                    f"({cfg_path})"
                ),
                "hint": "",
            }
        )
        if key_set:
            key_ok, key_detail, key_hint = True, f"{key_env}=set", ""
        elif file_ok and file_path is not None:
            key_ok, key_detail, key_hint = True, f"api_key_file={file_path}", ""
        elif allow_empty:
            key_ok = True
            key_detail = f"{key_env + '=unset, ' if key_env else ''}not required (allow_empty_key)"
            key_hint = ""
        elif key_env:
            key_detail = f"{key_env}=unset"
            key_hint = f"export {key_env}=... (never commit it)"
        elif key_file:
            key_detail = f"api_key_file not readable: {file_path}"
            key_hint = "Point api_key_file at an absolute path, or use api_key_env"
        else:
            key_detail = "no api_key_env declared"
            key_hint = "Set api_key_env in the model profile, or allow_empty_key for a local endpoint"
    except (OSError, ValueError) as exc:
        checks.append(
            {
                "name": "model_config",
                "ok": False,
                "detail": str(exc),
                "hint": (
                    "Copy skills/tianwen-cryptanalysis/assets/model.template.json, "
                    "set endpoint/api_model/api_key_env, "
                    f"then pass --model-config or export {MODEL_CONFIG_ENV}"
                ),
            }
        )
        key_detail = "no usable model profile"
        key_hint = "Create a model profile first"

    checks.append(
        {
            "name": "model_api_key",
            "ok": key_ok,
            "detail": key_detail,
            "hint": key_hint,
        }
    )

    oracles = sorted((TIANWEN_ROOT / "oracles").glob("*.py"))
    checks.append(
        {
            "name": "oracles",
            "ok": bool(oracles),
            "detail": ", ".join(o.name for o in oracles) or "none",
            "hint": "" if oracles else "No oracle scripts found under vendor/tianwen-agent/oracles",
        }
    )

    # A missing compiler or POSIX shell degrades optional capabilities but does
    # not block the default campaign, so both are warnings rather than readiness
    # gates. A usable model profile and its credential are mandatory.
    blocking = {"python", "vendored_source", "environment", "oracles", "model_config"}
    ok = all(c["ok"] for c in checks if c["name"] in blocking)

    gaps = [c["name"] for c in checks if c["name"] in blocking and not c["ok"]]
    if not ok:
        next_step = f"Fix these first: {', '.join(gaps)}"
    elif not key_ok:
        next_step = f"Model profile is ready. {key_hint}"
    else:
        next_step = (
            "Ready. Run a campaign: python skills/tianwen-cryptanalysis/scripts/"
            "tianwen_ctl.py run --challenge <config.json>"
        )

    resolved_profile = model_config_path(getattr(args, "model_config", None))
    payload = {
        "ready": ok and key_ok,
        "model_config": str(resolved_profile) if resolved_profile else "",
        "checks": checks,
        "warnings": warnings,
        "next_step": next_step,
    }
    emit(payload, args.json)
    return 0 if payload["ready"] else 1


# -------------------------------------------------------------------------- install


def cmd_install(args: argparse.Namespace) -> int:
    if not (TIANWEN_ROOT / "pyproject.toml").is_file():
        print(f"error: vendored source missing at {TIANWEN_ROOT}", file=sys.stderr)
        return 1
    if not venv_python().is_file():
        print(f"creating venv at {VENV_DIR}")
        rc = subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)]).returncode
        if rc != 0:
            return rc
    py = venv_python()
    target = ".[scientific]" if args.scientific else "."
    print(f"installing {target} into {py}")
    rc = subprocess.run(
        [str(py), "-m", "pip", "install", "--upgrade", "pip", "--quiet"],
        cwd=str(TIANWEN_ROOT),
    ).returncode
    if rc != 0:
        return rc
    rc = subprocess.run(
        [str(py), "-m", "pip", "install", "-e", target],
        cwd=str(TIANWEN_ROOT),
    ).returncode
    if rc != 0:
        return rc
    print("\nenvironment ready")
    print(f"  interpreter : {py}")
    print(f"  scientific  : {args.scientific}")
    print("  next        : create a model profile from")
    print("                skills/tianwen-cryptanalysis/assets/model.template.json,")
    print("                export its api_key_env, then run `doctor`")
    return 0


# ------------------------------------------------------------------------------ run


def prepare_challenge(args: argparse.Namespace, py: Path) -> Path:
    """Return a challenge path that points `worker_python` at the managed venv.

    Bundled configs ship a POSIX `.venv/bin/python` path. On Windows, and whenever the
    operator uses an out-of-tree data dir, that path does not resolve. Tianwen would
    then silently fall back to whatever interpreter launched it, which is correct here
    but opaque. Writing an explicit copy keeps preflight honest.
    """
    src = Path(args.challenge).expanduser().resolve()
    if not src.is_file():
        raise SystemExit(f"challenge not found: {src}")
    spec = json.loads(src.read_text(encoding="utf-8-sig"))

    # Guard against an uncompiled draft. Tianwen pins oracles by digest; a missing
    # sha256 makes PinnedOracle skip integrity checking entirely, which silently removes
    # the guarantee that agents cannot tamper with the verifier.
    if not str((spec.get("oracle") or {}).get("sha256") or "").strip():
        raise SystemExit(
            f"{src.name} has no oracle.sha256.\n"
            "Compile it first so the oracle is pinned:\n"
            f"  python skills/tianwen-cryptanalysis/scripts/compile_challenge.py {src} -o challenge.json --verify-oracle"
        )

    team = dict(spec.get("team") or {})
    team["worker_python"] = str(py)
    if args.allow_shell:
        team["enable_shell"] = True
    if args.enable_web:
        team["enable_web_search"] = True
    spec["team"] = team

    tmp = Path(tempfile.mkdtemp(prefix="tianwen-challenge-")) / src.name
    tmp.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return tmp


def launch(cmd: list[str], ddir: Path, background: bool) -> int:
    """Run a Tianwen command, either attached to this terminal or detached.

    Detaching matters for long campaigns: an agent that blocks on the foreground
    process burns its own context for hours. The log file plus the ledger give it
    two independent ways to observe progress afterwards.
    """
    if background:
        log_dir = ddir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"campaign-{int(time.time())}.log"
        with log_file.open("w", encoding="utf-8") as handle:
            proc = subprocess.Popen(
                cmd,
                cwd=str(TIANWEN_ROOT),
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        print(f"detached  : pid={proc.pid} log={log_file}")
        print("Follow progress with: python tianwen_ctl.py status --follow")
        return 0
    return subprocess.run(cmd, cwd=str(TIANWEN_ROOT)).returncode


def cmd_run(args: argparse.Namespace) -> int:
    py = require_venv()
    model_path, _ = require_model_config(getattr(args, "model_config", None))
    challenge = prepare_challenge(args, py)
    ddir = data_dir(args.data_dir)
    ddir.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(py),
        str(TIANWEN_ROOT / "run_tianwen.py"),
        "--challenge",
        str(challenge),
        "--config",
        str(model_path),
        "--data-dir",
        str(ddir),
    ]
    if args.max_calls is not None:
        cmd += ["--max-calls", str(args.max_calls)]
    if args.max_tools is not None:
        cmd += ["--max-tools", str(args.max_tools)]
    if args.parallel is not None:
        cmd += ["--parallel", str(args.parallel)]
    if args.guidance:
        cmd += ["--guidance", args.guidance]
    cmd.append("--start")

    print(f"challenge : {Path(args.challenge).resolve()}")
    print(f"model     : {model_path}")
    print(f"ledger    : {ledger_path(args.data_dir)}")
    print(f"command   : {' '.join(cmd)}")
    return launch(cmd, ddir, args.background)


def cmd_resume(args: argparse.Namespace) -> int:
    """Continue an existing campaign, optionally raising its budget.

    Tianwen persists the wake queue and the team state in the ledger, so a run
    stopped by `budget_exhausted`, a network fault or Ctrl-C picks up where it
    left off. `--add-calls` is the sanctioned way to buy more search: it mutates
    the stored ceiling instead of starting a fresh campaign that would discard
    the memory files and the graveyard.
    """
    ddir = data_dir(args.data_dir)
    ledger = ledger_path(args.data_dir)
    if not ledger.is_file():
        raise SystemExit(f"No ledger at {ledger}. Start a campaign first.")

    conn = sqlite3.connect(ledger)
    try:
        row = conn.execute("SELECT id, status FROM campaigns WHERE id = ?", (args.campaign,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SystemExit(f"campaign {args.campaign} is not in {ledger}")

    py = require_venv()
    model_path, _ = require_model_config(getattr(args, "model_config", None))

    cmd = [
        str(py),
        str(TIANWEN_ROOT / "run_tianwen.py"),
        "--config",
        str(model_path),
        "--data-dir",
        str(ddir),
        "--resume",
        args.campaign,
    ]
    if args.add_calls:
        cmd += ["--add-calls", str(args.add_calls)]
    if args.add_tools:
        cmd += ["--add-tools", str(args.add_tools)]
    if args.parallel is not None:
        cmd += ["--parallel", str(args.parallel)]
    if args.guidance:
        cmd += ["--guidance", args.guidance]
    if args.sync_compute:
        cmd += ["--sync-compute"]

    print(f"campaign  : {args.campaign} (was {row[1]})")
    print(f"model     : {model_path}")
    print(f"ledger    : {ledger}")
    print(f"command   : {' '.join(cmd)}")
    return launch(cmd, ddir, args.background)


# --------------------------------------------------------------------------- status


def connect(data_dir_override: str | None = None, readonly: bool = True) -> sqlite3.Connection:
    path = ledger_path(data_dir_override)
    if not path.is_file():
        raise SystemExit(f"No ledger at {path}. Start a campaign first.")
    if readonly:
        # Percent-encode so Windows drive letters and spaces survive the URI form.
        uri = path.resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True)
    return sqlite3.connect(path)


def campaign_summary(conn: sqlite3.Connection, cid: str) -> dict[str, Any] | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (cid,)).fetchone()
    if row is None:
        return None
    camp = dict(row)
    agents = [dict(a) for a in conn.execute("SELECT * FROM agents WHERE campaign_id = ?", (cid,))]
    oracle_ok = conn.execute(
        "SELECT COUNT(*) FROM oracle_receipts WHERE campaign_id = ? AND passed = 1", (cid,)
    ).fetchone()[0]
    total_oracle = conn.execute(
        "SELECT COUNT(*) FROM oracle_receipts WHERE campaign_id = ?", (cid,)
    ).fetchone()[0]
    board = [
        dict(m)
        for m in conn.execute(
            "SELECT seq, author, kind, body, created_at FROM board_messages "
            "WHERE campaign_id = ? ORDER BY seq DESC LIMIT 8",
            (cid,),
        )
    ]
    board.reverse()
    prompt_t = int(camp.get("total_prompt_tokens") or 0)
    cached_t = int(camp.get("total_cached_tokens") or 0)
    return {
        "campaign_id": camp["id"],
        "title": camp["title"],
        "status": camp["status"],
        "stop_reason": camp.get("stop_reason"),
        "oracle_passed": bool(camp.get("oracle_passed")),
        "budget": {
            "model_calls": f"{camp['used_model_calls']}/{camp['max_model_calls']}",
            "tool_calls": f"{camp['used_tool_calls']}/{camp['max_tool_calls']}",
            "kv_cache_hit": f"{(100.0 * cached_t / prompt_t):.1f}%" if prompt_t else "n/a",
        },
        "oracle_receipts": {"passed": oracle_ok, "total": total_oracle},
        "curriculum_stage_index": camp.get("curriculum_stage_idx"),
        "agents": [
            {
                "name": a["name"],
                "state": a["state"],
                "isolation": a.get("isolation_mode"),
                "wakes": a.get("wake_count"),
                "llm_calls": a.get("total_llm_calls"),
                "tool_calls": a.get("total_tool_calls"),
                "activity": a.get("current_activity"),
            }
            for a in agents
        ],
        "recent_board": [
            {"seq": m["seq"], "author": m["author"], "kind": m["kind"], "body": m["body"][:400]} for m in board
        ],
    }


def cmd_list(args: argparse.Namespace) -> int:
    conn = connect(args.data_dir)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM campaigns ORDER BY created_at DESC").fetchall()
    if args.json:
        emit({"campaigns": [dict(r) for r in rows]}, True)
        return 0
    if not rows:
        print("No campaigns in the ledger.")
        return 0
    for r in rows:
        print(
            f"{r['id']:24s} {r['status']:18s} oracle_ok={bool(r['oracle_passed'])!s:5s} "
            f"calls={r['used_model_calls']:4d}/{r['max_model_calls']:<4d} {r['title'][:48]}"
        )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    conn = connect(args.data_dir)
    if args.campaign:
        cid = args.campaign
    else:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT id FROM campaigns ORDER BY created_at DESC LIMIT 1").fetchone()
        if row is None:
            print("No campaigns in the ledger.")
            return 0
        cid = row["id"]

    if args.follow:
        try:
            while True:
                conn.close()
                conn = connect(args.data_dir)
                summary = campaign_summary(conn, cid)
                if summary is None:
                    print(f"campaign {cid} not found")
                    return 1
                os.system("cls" if platform.system() == "Windows" else "clear")
                print(f"{cid} | {summary['status']} | calls={summary['budget']['model_calls']} "
                      f"| oracle_passed={summary['oracle_passed']}")
                for a in summary["agents"]:
                    print(f"  @{a['name']:14s} {a['state']:8s} wakes={a['wakes']:<3d} {a['activity']}")
                if summary["status"] in ("solved", "stopped", "budget_exhausted", "idle_converged"):
                    print("\nterminal state reached")
                    emit(summary, False)
                    return 0
                time.sleep(max(2, args.interval))
        except KeyboardInterrupt:
            print("\nstopped following")
            return 0

    summary = campaign_summary(conn, cid)
    if summary is None:
        print(f"campaign {cid} not found", file=sys.stderr)
        return 1
    emit(summary, args.json)
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    py = require_venv()
    cmd = [
        str(py),
        str(TIANWEN_ROOT / "run_tianwen.py"),
        "--data-dir",
        str(data_dir(args.data_dir)),
        "--post",
        args.campaign,
        "--message",
        args.message,
    ]
    return subprocess.run(cmd, cwd=str(TIANWEN_ROOT)).returncode


# --------------------------------------------------------------------------- report


def cmd_report(args: argparse.Namespace) -> int:
    conn = connect(args.data_dir)
    summary = campaign_summary(conn, args.campaign)
    if summary is None:
        print(f"campaign {args.campaign} not found", file=sys.stderr)
        return 1

    conn.row_factory = sqlite3.Row
    receipts = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM oracle_receipts WHERE campaign_id = ? ORDER BY id", (args.campaign,)
        )
    ]
    camp = dict(
        conn.execute("SELECT * FROM campaigns WHERE id = ?", (args.campaign,)).fetchone()
    )
    challenge = json.loads(camp.get("challenge_json") or "{}")
    passing = [r for r in receipts if r.get("passed")]

    if args.json:
        payload = {"summary": summary, "receipts": receipts}
        if args.output:
            out = Path(args.output).expanduser().resolve()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"wrote {out}")
        else:
            emit(payload, True)
        return 0

    lines = [
        f"# Campaign report — {summary['title']}",
        "",
        f"- **Campaign ID**: `{summary['campaign_id']}`",
        f"- **Status**: `{summary['status']}`" + (f" (stop_reason: `{summary['stop_reason']}`)" if summary["stop_reason"] else ""),
        f"- **Oracle certified**: {'YES' if summary['oracle_passed'] else 'NO'}",
        f"- **Target**: {challenge.get('target_complexity', 'n/a')}",
        f"- **Budget used**: {summary['budget']['model_calls']} model calls, "
        f"{summary['budget']['tool_calls']} tool calls, KV cache {summary['budget']['kv_cache_hit']}",
        f"- **Verifier receipts**: {len(passing)} passed out of {len(receipts)} submitted",
        "",
        "## Oracle-pinned target",
        "",
        "```json",
        json.dumps(challenge.get("oracle", {}), ensure_ascii=False, indent=2),
        "```",
        "",
        "## Team",
        "",
        "| agent | isolation | state | wakes | llm calls | tool calls |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for a in summary["agents"]:
        lines.append(
            f"| `{a['name']}` | {a['isolation']} | {a['state']} | {a['wakes']} | {a['llm_calls']} | {a['tool_calls']} |"
        )

    lines += ["", "## Verification receipts", ""]
    if receipts:
        lines += ["| # | agent | passed | witness | verifier response |", "| --- | --- | --- | --- | --- |"]
        for i, r in enumerate(receipts, 1):
            witness = str(r.get("witness_json") or "")[:80].replace("\n", " ").replace("|", "\\|")
            result = str(r.get("result_json") or "")[:160].replace("\n", " ").replace("|", "\\|")
            lines.append(
                f"| {i} | `{r.get('agent_name')}` | {'YES' if r.get('passed') else 'no'} | `{witness}` | {result} |"
            )
    else:
        lines.append("_No oracle submissions were recorded._")

    lines += ["", "## Board transcript (most recent)", ""]
    for m in summary["recent_board"]:
        lines.append(f"**#{m['seq']} @{m['author']} ({m['kind']})**")
        lines.append("")
        lines.append(m["body"])
        lines.append("")

    lines += [
        "## Scope statement",
        "",
        "Every result above refers only to the exact target instance and parameters pinned by the",
        "oracle digest, and only to instances the verifier accepted. Unverified claims carry no weight.",
        "",
    ]

    text = "\n".join(lines)
    if args.output:
        out = Path(args.output).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"wrote {out}")
    else:
        print(text)
    return 0


# --------------------------------------------------------------------------- oracles


def cmd_doctor_oracles(args: argparse.Namespace) -> int:
    """Prove each bundled oracle rejects an empty witness, using Tianwen's own runner.

    An oracle that accepts `{}` would certify fabricated results, so this check is the
    cheapest possible guard against a broken or tampered target definition.
    """
    if PinnedOracle is None:
        emit({"error": "could not import tianwen_agent.oracle from the vendored source"}, args.json)
        return 1
    py = venv_python() if venv_python().is_file() else Path(sys.executable)
    oracle_dir = TIANWEN_ROOT / "oracles"
    results = []
    for script in sorted(oracle_dir.glob("*.py")):
        try:
            oracle = PinnedOracle(
                {"script_path": str(script), "parameters": {}, "sha256": ""},
                python_exe=str(py),
            )
            res = oracle.evaluate({})
            rejects = res.get("passed") is False and bool(res.get("mismatches"))
            results.append(
                {
                    "oracle": script.name,
                    "sha256": sha256_file(script)[:16],
                    "ok": rejects,
                    "detail": (
                        "rejects empty witness"
                        if rejects
                        else f"accepted an empty witness or returned no mismatches: {res}"
                    ),
                }
            )
        except Exception as exc:
            results.append(
                {"oracle": script.name, "sha256": "", "ok": False, "detail": f"{type(exc).__name__}: {exc}"}
            )
    all_ok = bool(results) and all(r["ok"] for r in results)
    emit({"oracles": results, "all_ok": all_ok}, args.json)
    return 0 if all_ok else 1


# ---------------------------------------------------------------------------- serve


def cmd_serve(args: argparse.Namespace) -> int:
    py = require_venv()
    model_path, _ = require_model_config(getattr(args, "model_config", None))
    ddir = data_dir(args.data_dir)
    ddir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(py),
        str(TIANWEN_ROOT / "run_tianwen.py"),
        "--config",
        str(model_path),
        "--data-dir",
        str(ddir),
        "--serve",
        "--host",
        args.host,
        "--port",
        str(args.port),
    ]
    print(f"Web Console: http://{args.host}:{args.port}/  (ledger={ddir / 'tianwen.sqlite3'})")
    print(f"model      : {model_path}")
    return subprocess.run(cmd, cwd=str(TIANWEN_ROOT)).returncode


def main() -> int:
    # Accept --json on either side of the subcommand. Agents routinely append flags
    # after the verb, so a global-only option is an easy way to get silent text output
    # where JSON was requested. Subparsers use SUPPRESS so they never clobber the global.
    json_flag = {"action": "store_true", "default": argparse.SUPPRESS, "help": "machine-readable output"}

    ap = argparse.ArgumentParser(description="Operator control plane for Tianwen-Agent.")
    ap.add_argument("--data-dir", default=None, help="ledger directory (default: repo runs/, or $TIANWEN_DATA_DIR)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="command", required=True)

    def add_parser(name: str, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--json", **json_flag)
        p.add_argument("--data-dir", default=argparse.SUPPRESS, help="ledger directory")
        return p

    model_help = (
        "OpenAI-compatible model profile JSON; falls back to $TIANWEN_MODEL_CONFIG. "
        "Required: copy assets/model.template.json and fill it in"
    )

    p_doctor = add_parser("doctor", "check interpreter, deps, oracle and model profile")
    p_doctor.add_argument("--model-config", default=None, help=model_help)
    p_install = add_parser("install", "create venv and install the vendored source")
    p_install.add_argument("--scientific", action="store_true", help="also install numpy/scipy/z3/pysat")

    p_run = add_parser("run", "launch a campaign")
    p_run.add_argument("--challenge", required=True, help="compiled challenge config")
    p_run.add_argument("--model-config", default=None, help=model_help)
    p_run.add_argument("--guidance", default="", help="operator guidance injected into the kickoff")
    p_run.add_argument("--max-calls", type=int, default=None, help="override max model calls")
    p_run.add_argument("--max-tools", type=int, default=None, help="override max tool calls")
    p_run.add_argument("--parallel", type=int, default=None, help="override parallel worker slots")
    p_run.add_argument("--allow-shell", action="store_true", help="permit local command execution")
    p_run.add_argument("--enable-web", action="store_true", help="permit web search and fetch")
    p_run.add_argument("--background", action="store_true", help="detach and log to runs/logs/")

    p_resume = add_parser("resume", "continue a stopped campaign")
    p_resume.add_argument("campaign")
    p_resume.add_argument("--model-config", default=None, help=model_help)
    p_resume.add_argument("--add-calls", type=int, default=0, help="raise the model-call ceiling by N")
    p_resume.add_argument("--add-tools", type=int, default=0, help="raise the tool-call ceiling by N")
    p_resume.add_argument("--guidance", default="", help="message posted to the board before resuming")
    p_resume.add_argument("--parallel", type=int, default=None, help="override parallel worker slots")
    p_resume.add_argument("--sync-compute", action="store_true", help="re-apply the challenge compute profile")
    p_resume.add_argument("--background", action="store_true", help="detach and log to runs/logs/")

    p_status = add_parser("status", "read campaign progress")
    p_status.add_argument("campaign", nargs="?", default=None)
    p_status.add_argument("--follow", action="store_true", help="poll until a terminal state")
    p_status.add_argument("--interval", type=int, default=5, help="seconds between polls")

    add_parser("list", "list campaigns in the ledger")

    p_post = add_parser("post", "send operator guidance to a campaign")
    p_post.add_argument("campaign")
    p_post.add_argument("message")

    p_report = add_parser("report", "export a verification report")
    p_report.add_argument("campaign")
    p_report.add_argument("-o", "--output", default=None, help="write markdown to this path")

    add_parser("doctor-oracles", "prove each bundled oracle rejects empty witnesses")

    p_serve = add_parser("serve", "start the local Web Console")
    p_serve.add_argument("--model-config", default=None, help=model_help)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8798)

    args = ap.parse_args()

    handlers = {
        "doctor": cmd_doctor,
        "install": cmd_install,
        "run": cmd_run,
        "resume": cmd_resume,
        "status": cmd_status,
        "list": cmd_list,
        "post": cmd_post,
        "report": cmd_report,
        "doctor-oracles": cmd_doctor_oracles,
        "serve": cmd_serve,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
