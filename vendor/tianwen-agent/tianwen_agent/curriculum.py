"""Optional multi-stage Curriculum / Round Ladder support (zero-spoiler, oracle-pinned)."""

from __future__ import annotations

from typing import Any


def get_curriculum_stages(challenge: dict[str, Any]) -> list[dict[str, Any]]:
    """Return ordered curriculum stages if enabled in challenge config, else empty list."""
    cur = challenge.get("curriculum")
    if not isinstance(cur, dict) or not cur.get("enabled", False):
        return []
    raw_stages = cur.get("stages") or []
    stages: list[dict[str, Any]] = []
    for idx, st in enumerate(raw_stages):
        if not isinstance(st, dict):
            continue
        item = dict(st)
        item.setdefault("id", f"stage_{idx + 1}")
        item.setdefault("label", item["id"])
        item.setdefault("oracle_parameters", {})
        stages.append(item)
    if stages and not any(s.get("is_final") for s in stages):
        stages[-1]["is_final"] = True
    return stages


def is_curriculum_enabled(challenge: dict[str, Any]) -> bool:
    return len(get_curriculum_stages(challenge)) >= 2


def get_active_stage(challenge: dict[str, Any], stage_idx: int) -> dict[str, Any] | None:
    stages = get_curriculum_stages(challenge)
    if not stages:
        return None
    clamped = max(0, min(int(stage_idx), len(stages) - 1))
    return stages[clamped]


def get_stage_by_id(challenge: dict[str, Any], stage_id: str) -> tuple[int, dict[str, Any]] | None:
    want = str(stage_id or "").strip().lower()
    for idx, st in enumerate(get_curriculum_stages(challenge)):
        if str(st.get("id", "")).strip().lower() == want:
            return idx, st
    return None


def is_final_stage(challenge: dict[str, Any], stage_idx: int) -> bool:
    stages = get_curriculum_stages(challenge)
    if not stages:
        return True
    clamped = max(0, min(int(stage_idx), len(stages) - 1))
    return bool(stages[clamped].get("is_final")) or (clamped == len(stages) - 1)


def stage_call_cap(stage: dict[str, Any], total_max_calls: int) -> int | None:
    """Optional warmup model-call budget cap so warmup stages never starve the final target."""
    if stage.get("is_final"):
        return None
    if stage.get("max_model_calls") is not None:
        return max(1, int(stage["max_model_calls"]))
    share = stage.get("max_model_calls_share")
    if share is not None:
        return max(1, int(round(float(share) * float(total_max_calls))))
    return None


def get_seeded_solver_gate(stage: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return normalized multi-seed algorithmic verification gate if enabled on a curriculum stage."""
    if not isinstance(stage, dict):
        return None
    raw = stage.get("seeded_solver_gate")
    if not isinstance(raw, dict) or not raw.get("enabled", False):
        return None
    return {
        "enabled": True,
        "num_seeds": max(2, int(raw.get("num_seeds", 3))),
        "timeout_seconds": max(5, min(180, int(raw.get("timeout_seconds", 30)))),
        "distinct_fields": [str(x) for x in (raw.get("distinct_fields") or ["h0_hex"])],
        "require_distinct_xor_pair": [str(x) for x in (raw.get("require_distinct_xor_pair") or [])],
    }


def format_curriculum_prompt_section(challenge: dict[str, Any]) -> str:
    """Static curriculum ladder overview for the system prompt (preserves KV cache)."""
    stages = get_curriculum_stages(challenge)
    if not stages:
        return ""
    lines = [
        "## Progressive Curriculum Ladder",
        "This campaign climbs a verified difficulty ladder using the same pinned oracle so scalable mathematical primitives can be discovered and validated before the final target:",
    ]
    for idx, st in enumerate(stages, 1):
        tag = " [FINAL TARGET]" if st.get("is_final") else " [WARMUP]"
        params = st.get("oracle_parameters") or {}
        note = str(st.get("goal_note") or "").strip()
        gate = get_seeded_solver_gate(st)
        gate_txt = (
            f" [Requires `verify_oracle(solver_script=...)` passing {gate['num_seeds']} fresh random seeds "
            f"with distinct witnesses in <={gate['timeout_seconds']}s/seed]"
            if gate
            else ""
        )
        lines.append(f"{idx}. **`{st['id']}` — {st['label']}**{tag} (`oracle_parameters={params}`){gate_txt}: {note}")
    lines.append(
        "- Call `verify_oracle(witness=...)` (or `verify_oracle(solver_script=...)` for multi-seed algorithmic warmup stages) "
        "to certify the active stage, or pass `stage_id=...` to certify the final target directly at any time. "
        "Passing a warmup stage unlocks the next rung automatically; only certifying the FINAL stage completes the campaign."
    )
    return "\n".join(lines)


def format_active_stage_banner(
    challenge: dict[str, Any],
    *,
    stage_idx: int,
    used_calls: int,
    stage_start_calls: int,
    total_max_calls: int,
) -> str:
    """Dynamic per-wake banner showing the active curriculum stage (injected in user message, not system prompt)."""
    stages = get_curriculum_stages(challenge)
    if not stages:
        return ""
    clamped = max(0, min(int(stage_idx), len(stages) - 1))
    st = stages[clamped]
    tag = "FINAL TARGET" if is_final_stage(challenge, clamped) else f"WARMUP {clamped + 1}/{len(stages)}"
    cap = stage_call_cap(st, total_max_calls)
    cap_txt = ""
    if cap is not None:
        spent = max(0, int(used_calls) - int(stage_start_calls))
        cap_txt = f" | stage budget: {spent}/{cap} calls (auto-advances at cap)"
    gate = get_seeded_solver_gate(st)
    gate_line = ""
    if gate:
        gate_line = (
            f"\n  Algorithmic Gate: submit `verify_oracle(solver_script='<path>')` where the script accepts "
            f"`--seed <int>` (or env `TIANWEN_ORACLE_SEED`) and prints a JSON witness; must produce "
            f"{gate['num_seeds']} distinct valid witnesses within {gate['timeout_seconds']}s/seed."
        )
    return (
        f"\n- **Active Curriculum Stage [{tag}]**: `{st['id']}` — {st['label']} "
        f"(`oracle_parameters={st.get('oracle_parameters')}`{cap_txt})\n"
        f"  Goal: {st.get('goal_note', '')}{gate_line}"
    )
