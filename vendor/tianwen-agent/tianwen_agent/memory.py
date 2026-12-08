"""4-layer hard-capped structured collective memory (`memory/*.md`, zero silent truncation)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


# Hard UTF-8 byte caps enforced at write/edit time so injected memory NEVER silently truncates.
MEMORY_BYTE_CAPS: dict[str, int | None] = {
    "memory/PRIMITIVES.md": 4096,
    "memory/GRAVEYARD.md": 3072,
    "memory/ACTIVE_LEDGER.md": 4096,
    "memory/ASSUMPTIONS.md": 2560,
    "memory/CAMPAIGN_SUMMARY.md": 4096,
    "memory/ARCHIVE_LOG.md": None,  # Uncapped cold archive (never auto-injected)
}

# Standard specialists and @lead receive all 4 structured layers (<= 13.5 KB total, 100% intact).
STANDARD_INJECT_ORDER = (
    "memory/PRIMITIVES.md",
    "memory/GRAVEYARD.md",
    "memory/ACTIVE_LEDGER.md",
    "memory/ASSUMPTIONS.md",
)

# Cold Fresh-Slate `clean_room` subagents NEVER see ACTIVE_LEDGER or CAMPAIGN_SUMMARY—
# only representation-agnostic primitives, compact dead ends, and shared assumptions to invert.
CLEAN_ROOM_INJECT_ORDER = (
    "memory/PRIMITIVES.md",
    "memory/GRAVEYARD.md",
    "memory/ASSUMPTIONS.md",
)


def _sha256_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:16]


def parse_memory_hashes(raw: str | None) -> dict[str, str]:
    """Parse per-file SHA-256 hash map from `agents.last_knowledge_hash`."""
    s = str(raw or "").strip()
    if not s or not s.startswith("{"):
        return {}
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except json.JSONDecodeError:
        pass
    return {}


def serialize_memory_hashes(hashes: dict[str, str]) -> str:
    return json.dumps(hashes, sort_keys=True, ensure_ascii=False)


def memory_file_budget_meta(rel_path: str, content: str) -> dict[str, int] | None:
    """Return UTF-8 byte usage, cap, and remaining headroom for hard-capped memory files (or None if uncapped)."""
    norm = str(rel_path).strip("/")
    cap = MEMORY_BYTE_CAPS.get(norm)
    if cap is None:
        return None
    size = len(content.encode("utf-8"))
    return {
        "utf8_bytes": size,
        "byte_cap": cap,
        "bytes_remaining": cap - size,
    }


def format_memory_budget_status(ws_dir: Path) -> str:
    """Render a compact UTF-8 byte headroom summary of all capped `memory/*.md` files for `@lead`."""
    lines: list[str] = ["### Capped Memory Byte Budgets (UTF-8 — Check Remaining Headroom Before Editing)"]
    shown = 0
    for rel, cap in MEMORY_BYTE_CAPS.items():
        if cap is None:
            continue
        fp = ws_dir / rel
        if not fp.is_file():
            continue
        size = len(fp.read_text(encoding="utf-8", errors="replace").encode("utf-8"))
        rem = cap - size
        warn = " ⚠️ NEAR CAP — prune/archive superseded lines BEFORE adding!" if rem < 256 else ""
        lines.append(f"- `{rel}`: `{size}/{cap} B` (`{rem} B` remaining){warn}")
        shown += 1
    return "\n".join(lines) if shown > 0 else ""


def check_memory_write_budget(rel_path: str, content: str) -> str | None:
    """Return an actionable error message (with top-5 fattest lines) if a capped memory file exceeds its hard byte budget."""
    norm = str(rel_path).strip("/")
    cap = MEMORY_BYTE_CAPS.get(norm)
    if cap is None:
        return None
    size = len(content.encode("utf-8"))
    if size <= cap:
        return None
    over = size - cap
    line_sizes: list[tuple[int, int, str]] = []
    for idx, ln in enumerate(content.splitlines(), 1):
        b = len(ln.encode("utf-8"))
        if b > 0:
            prev = ln.strip()[:72]
            line_sizes.append((b, idx, prev))
    line_sizes.sort(key=lambda t: (-t[0], t[1]))
    fat_summary = "; ".join(f"L{idx}({b}B): {prev!r}" for b, idx, prev in line_sizes[:5])
    return (
        f"Memory budget exceeded for `{norm}`: {size} bytes > hard cap {cap} bytes (trim at least {over} bytes; "
        f"note Unicode symbols like →/≥/⊕ cost 3 UTF-8 bytes each). "
        f"Heaviest lines: {fat_summary}. "
        f"Prune superseded entries in `{norm}` and move verbose history to uncapped `memory/ARCHIVE_LOG.md`."
    )


def starter_memory_files(challenge: dict[str, Any] | None = None) -> dict[str, str]:
    """Generate clean starter templates for the 4-layer bounded collective memory."""
    title = str((challenge or {}).get("title") or "Cryptanalysis Campaign").strip()
    return {
        "memory/PRIMITIVES.md": (
            "# Verified Mathematical Primitives & Reusable Tools (Hard Cap: 4 KB)\n\n"
            "> Representation-agnostic facts, hardware throughput benchmarks, verified local reductions,\n"
            "> and reusable code entrypoints (`path::symbol`).\n"
            "> **CLEAN-ROOM RULE**: Keep active-track plans and literature attack recipes strictly OUT of this file (`clean_room` subagents read it).\n\n"
            "- `shared/CHALLENGE.md`: Authoritative zero-spoiler challenge specification.\n"
        ),
        "memory/GRAVEYARD.md": (
            "# Falsified Dead Ends & Scoped Lower Bounds (Hard Cap: 3 KB)\n\n"
            "> 1 line per dead end: `[approach + explicit assumptions] -> verified bound (#seq)`.\n"
            "> Record only the specific `(approach + framing)` pair that failed—never bury a valid local primitive itself.\n\n"
            "- *(None recorded yet.)*\n"
        ),
        "memory/ACTIVE_LEDGER.md": (
            "# Active Tracks & End-to-End Bottlenecks (Hard Cap: 4 KB)\n\n"
            "> Maintained by `@lead`. Track both target existence/density and constructive solver cost.\n"
            "> Note `[SOLVER-GAP]` when existence is established without a sub-target solver, and state explicit assumptions on bounds.\n\n"
            "| Active Track | Target Existence / Density | Constructive Solver Cost & Bottleneck | Owner |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| *(pending)* | *(unmeasured)* | *(unmeasured)* | — |\n"
        ),
        "memory/ASSUMPTIONS.md": (
            "# Shared Untested Assumptions (Hard Cap: 2.5 KB)\n\n"
            "> List 3–8 unspoken modeling choices currently shared by active tracks (e.g., representation basis,\n"
            "> decomposition boundary, fixed vs. free variables). Prime inversion targets for `clean_room` subagents.\n\n"
            "- *(No dominant track assumptions formed yet.)*\n"
        ),
        "memory/CAMPAIGN_SUMMARY.md": (
            f"# {title} — Campaign Scorecard (Hard Cap: 4 KB)\n\n"
            "## Key Milestones & Best Verified Complexity\n"
            "- *(Maintained by `@lead` as curriculum stages and major waves settle.)*\n\n"
            "## Certified Oracle Receipts\n"
            "- *(None yet.)*\n"
        ),
        "memory/ARCHIVE_LOG.md": (
            "# Tianwen-Agent Cold Archive Log (Uncapped — Never Auto-Injected)\n\n"
            "> Superseded details moved out of capped living memory files. Inspect via `read_file` or `grep_files` if needed.\n"
        ),
    }


def init_structured_memory(ws_dir: Path, challenge: dict[str, Any] | None = None) -> None:
    """Create starter 4-layer structured memory files inside `workspace/memory/`."""
    (ws_dir / "memory").mkdir(parents=True, exist_ok=True)
    for rel, content in starter_memory_files(challenge).items():
        (ws_dir / rel).write_text(content, encoding="utf-8")


def has_structured_memory(ws_dir: Path) -> bool:
    return (ws_dir / "memory" / "PRIMITIVES.md").is_file()


def collect_memory_injection(
    ws_dir: Path,
    *,
    clean_room: bool = False,
    last_hashes: dict[str, str],
    force_all: bool = False,
) -> tuple[str, dict[str, str]]:
    """Build lossless prompt injection of updated structured memory files."""
    updated_hashes = dict(last_hashes)
    if not has_structured_memory(ws_dir):
        return "", updated_hashes

    blocks: list[str] = []
    target_files = CLEAN_ROOM_INJECT_ORDER if clean_room else STANDARD_INJECT_ORDER
    for rel in target_files:
        fp = ws_dir / rel
        if not fp.is_file():
            continue
        text = fp.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        h = _sha256_short(text)
        if force_all or h != updated_hashes.get(rel):
            updated_hashes[rel] = h
            blocks.append(f"## `{rel}`\n{text}")
    return ("\n\n" + "\n\n".join(blocks)) if blocks else "", updated_hashes
