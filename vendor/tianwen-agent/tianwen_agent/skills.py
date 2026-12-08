"""Progressive-disclosure skill registry for Tianwen-Agent (with role scoping & optional extra_skills_dir)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re


SKILLS_DIR = Path(__file__).resolve().parent / "skills"
_REPO_ROOT = Path(__file__).resolve().parent.parent
_VALID_SKILL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


@dataclass(frozen=True)
class SkillMeta:
    name: str
    description: str
    path: Path
    roles: tuple[str, ...] = ()


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
        if ":" in lines[idx]:
            k, v = lines[idx].split(":", 1)
            meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    if end_idx is None:
        return {}, text
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


def _skill_visible_to_role(sm: SkillMeta, role: str | None) -> bool:
    if not sm.roles:
        return True
    if role is None:
        return False
    return role.strip().lower() in sm.roles


def _resolve_skill_roots(
    skills_dir: Path | None = None,
    extra_skills_dir: str | Path | None = None,
) -> list[Path]:
    roots: list[Path] = [skills_dir or SKILLS_DIR]
    if extra_skills_dir:
        ep = Path(extra_skills_dir).expanduser()
        if not ep.is_absolute() and not ep.is_dir():
            cand = _REPO_ROOT / ep
            if cand.is_dir():
                ep = cand
        if ep.is_dir():
            roots.append(ep)
    return roots


def discover_skills(
    skills_dir: Path | None = None,
    *,
    role: str | None = None,
    extra_skills_dir: str | Path | None = None,
) -> dict[str, SkillMeta]:
    """Discover packaged and optional external skills visible to `role` without loading their bodies."""
    out: dict[str, SkillMeta] = {}
    for root in _resolve_skill_roots(skills_dir, extra_skills_dir):
        if not root.is_dir():
            continue
        for p in sorted(root.glob("*/SKILL.md")):
            raw = p.read_text(encoding="utf-8", errors="replace")
            meta, _ = _parse_frontmatter(raw)
            name = (meta.get("name") or p.parent.name).strip().lower()
            desc = (meta.get("description") or "").strip()
            raw_roles = (meta.get("roles") or "").strip()
            roles = tuple(r.strip().lower() for r in raw_roles.split(",") if r.strip()) if raw_roles else ()
            if name and _VALID_SKILL_RE.match(name):
                sm = SkillMeta(name=name, description=desc, path=p, roles=roles)
                if _skill_visible_to_role(sm, role):
                    out[name] = sm
    return out


def format_skill_index(
    skills_dir: Path | None = None,
    *,
    role: str | None = None,
    extra_skills_dir: str | Path | None = None,
) -> str:
    """Compact 1-line-per-skill index injected into system prompts (progressive disclosure)."""
    skills = discover_skills(skills_dir, role=role, extra_skills_dir=extra_skills_dir)
    if not skills:
        return ""
    lines = [
        "## Optional Macro Skills (Load On Demand via `load_skill`)",
        "Use `load_skill(name=...)` only when relevant—these are concise contracts & criteria, never rigid scripts:",
    ]
    for name, sm in skills.items():
        lines.append(f"- `{name}`: {sm.description}")
    return "\n".join(lines)


def load_skill_text(
    name: str,
    skills_dir: Path | None = None,
    *,
    role: str | None = None,
    extra_skills_dir: str | Path | None = None,
) -> tuple[bool, str]:
    """Load the full body of one macro skill by name, enforcing optional `roles` restrictions."""
    key = str(name or "").strip().lower()
    if not _VALID_SKILL_RE.match(key):
        return False, f"Invalid skill name: {name!r}"
    all_visible = discover_skills(skills_dir, role=role, extra_skills_dir=extra_skills_dir)
    sm = all_visible.get(key)
    if sm is None:
        for root in _resolve_skill_roots(skills_dir, extra_skills_dir):
            cand = root / key / "SKILL.md"
            if cand.is_file():
                raw = cand.read_text(encoding="utf-8", errors="replace")
                meta, _ = _parse_frontmatter(raw)
                raw_roles = (meta.get("roles") or "").strip()
                roles = tuple(r.strip().lower() for r in raw_roles.split(",") if r.strip())
                if roles and (role or "").strip().lower() not in roles:
                    return False, f"Skill {key!r} is restricted to role(s) {list(roles)} (current role: {role!r})."
        avail = ", ".join(sorted(all_visible.keys())) or "(none)"
        return False, f"Unknown skill {key!r}. Available skills: {avail}"
    raw = sm.path.read_text(encoding="utf-8", errors="replace")
    _, body = _parse_frontmatter(raw)
    return True, body
