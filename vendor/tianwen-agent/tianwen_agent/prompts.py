"""Minimal, high-agency, primitive-general prompts for Lead Orchestrator & Dynamic Subagents."""

from __future__ import annotations

from typing import Any

from .compute import format_compute_prompt_section
from .curriculum import format_curriculum_prompt_section
from .skills import format_skill_index


COMMON_PRINCIPLES = """
## Working on the challenge
- Use the provided specification and test vectors. Record what you checked and what remains unresolved.
- Write inside `{owned_dir}/` and use shared files only if permitted by your workspace mode.
- Submit candidate results with `verify_oracle`. A successful check applies to the submitted instance and parameters.
- Use up to {max_turns} turns per wake. Save reproducible results and call `park_and_wait` when the assigned work is complete.
""".strip()


LEAD_ORCHESTRATOR_PRINCIPLES = """
## Role: `lead`
Coordinate the campaign within the configured budget ({parallel} parallel slots, up to {max_active} active subagents).
Use `spawn_agent` to assign work, `send_to_agent` to follow up, `kill_agent` to close completed assignments, and `wait_for_agents` to wait for results.
Use `switch_model` to select a configured model. Choose `zero_import` for an independent verification workspace or `clean_room` for a fresh workspace with limited inputs.
Load `campaign-overview` to keep `shared/plan.json` current for the Web Console.
Record verified observations in `memory/PRIMITIVES.md`.
Check candidate results with `verify_oracle` and report what passed under the stated challenge conditions. Record unresolved work when the budget ends.
""".strip()


ISOLATION_CONTRACTS: dict[str, str] = {
    "standard": (
        "- **Workspace Mode (`standard`)**: You own `{owned_dir}/` and may read/write verified shared utilities in `shared/` "
        "(never overwrite peers' `workers/<peer>/` files). Collaborate with active peers and `@lead` via `post_board`."
    ),
    "zero_import": (
        "- **Workspace Mode (`zero_import` — Standalone Double-Blind Verifier)**: You write **strictly inside `{owned_dir}/`** "
        "(and `results/FINAL_VERIFIED_REPORT.md` only after `oracle_passed > 0`). Build your own reference and verification scripts "
        "directly from the specification—**never** import `shared/` or teammate modules, catching convention/order bugs double-blind. "
        "Enforce honest all-step time/memory accounting, map open sub-`{target_bar}` feasibility windows, and audit claims constructively."
    ),
    "clean_room": (
        "- **Workspace Mode (`clean_room` — Cold Fresh-Slate Explorer)**: Active-track board chatter and `shared/` notes are intentionally "
        "hidden so you cannot be anchored by sunk-cost groupthink. Rely strictly on `shared/CHALLENGE.md`, `memory/PRIMITIVES.md`, "
        "`memory/GRAVEYARD.md`, `memory/ASSUMPTIONS.md`, and your assignment brief: invert a shared assumption or recombine verified "
        "primitives in `{owned_dir}/`, test with a self-contained script, publish falsifiable numbers via `post_board(kind='redteam', ...)`, "
        "and call `park_and_wait`."
    ),
}


def _extract_target_bar(challenge: dict[str, Any]) -> str:
    target_bar = str(challenge.get("target_complexity_short") or "").strip()
    if not target_bar:
        tc_full = str(challenge.get("target_complexity") or "").strip()
        target_bar = tc_full.split("time")[0].strip() if "time" in tc_full else (tc_full[:32] or "< 2^50")
    return target_bar


def _format_common_tail(
    challenge: dict[str, Any],
    *,
    include_compute: bool = True,
    include_skills: bool = True,
    role: str | None = None,
) -> str:
    team_cfg = challenge.get("team") or {}
    extra_skills = team_cfg.get("extra_skills_dir")
    skill_idx = format_skill_index(role=role, extra_skills_dir=extra_skills) if include_skills else ""
    skill_block = f"\n\n{skill_idx}" if skill_idx else ""
    curriculum_md = format_curriculum_prompt_section(challenge)
    curriculum_block = f"\n\n{curriculum_md}" if curriculum_md else ""
    spec_md = str(challenge.get("specification_markdown") or "").strip()
    compute_md = format_compute_prompt_section(challenge.get("compute")) if include_compute else ""
    compute_block = f"\n\n{compute_md}" if compute_md else ""
    witness_schema = challenge.get("oracle", {}).get("witness_schema") or {}
    schema_lines = "\n".join(f"- `{k}`: {v}" for k, v in witness_schema.items())
    return (
        f"{skill_block}{curriculum_block}\n\n"
        f"---\n\n"
        f"{spec_md}{compute_block}\n\n"
        f"### `verify_oracle` Witness Schema\n"
        f"{schema_lines}\n"
    )


def build_lead_system_prompt(
    *,
    name: str,
    owned_dir: str,
    max_turns_per_wake: int,
    challenge: dict[str, Any],
    available_models: list[dict[str, Any]] | None = None,
) -> str:
    """Build the primitive-general Lead Orchestrator system prompt."""
    team_cfg = challenge.get("team") or {}
    parallel = max(1, int(team_cfg.get("parallel", 4)))
    max_active = max(2, int(team_cfg.get("max_active_subagents", 10)))
    mission = LEAD_ORCHESTRATOR_PRINCIPLES.format(
        parallel=parallel,
        max_active=max_active,
    )
    models_lines = []
    for m in (available_models or []):
        desc = f" — {m['description']}" if m.get("description") else ""
        dtag = " (default)" if m.get("is_default") else ""
        models_lines.append(f"- `{m['alias']}` -> `{m['api_model']}` [{m.get('provider_host', '')}]{dtag}{desc}")
    models_block = (
        "\n\n## Available Model Pool (`spawn_agent` / `switch_model`)\n" + "\n".join(models_lines)
        if models_lines
        else ""
    )
    tail = _format_common_tail(challenge, include_compute=True, include_skills=True, role="lead")
    return (
        f"You are `{name}`, the Principal Investigator and Dynamic Orchestrator of Tianwen-Agent.\n\n"
        f"{mission}{models_block}"
        f"{tail}"
    )


def build_dynamic_subagent_prompt(
    *,
    name: str,
    role_title: str,
    brief: str,
    isolation_mode: str,
    owned_dir: str,
    max_turns_per_wake: int,
    challenge: dict[str, Any],
) -> str:
    """Build a minimal, high-agency system prompt for a dynamically spawned subagent."""
    target_bar = _extract_target_bar(challenge)
    iso = isolation_mode if isolation_mode in ISOLATION_CONTRACTS else "standard"
    iso_line = ISOLATION_CONTRACTS[iso].format(owned_dir=owned_dir, target_bar=target_bar)
    principles = COMMON_PRINCIPLES.format(owned_dir=owned_dir, max_turns=max_turns_per_wake)
    tail = _format_common_tail(challenge, include_compute=True, include_skills=True, role="subagent")
    return (
        f"You are subagent `{name}` (**{role_title.strip() or 'Research Specialist'}**) in Tianwen-Agent.\n\n"
        f"## Initial Assignment & Isolation Contract\n"
        f"{iso_line}\n\n"
        f"### Assignment Brief from `@lead`\n"
        f"{brief.strip()}\n\n"
        f"{principles}"
        f"{tail}"
    )
