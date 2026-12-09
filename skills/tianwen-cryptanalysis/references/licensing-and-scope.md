# Licensing and scope

Two different licences apply to this repository. Getting them confused creates legal
exposure, so this document is deliberately blunt.

## What is under which licence

| Path | Licence | Owner |
| --- | --- | --- |
| `vendor/tianwen-agent/**` | Tianwen-Agent Noncommercial License | Tianwen-Agent Contributors |
| `skills/tianwen-cryptanalysis/**` (workflow text and scripts) | MIT | this repository's author |
| `lib/`, `assets/`, `package.json`, `cordis.patch.yml` | MIT | this repository's author |
| `vendor/tianwen-agent/LICENSE` | upstream terms, unmodified | Tianwen-Agent Contributors |

The vendored source is a **verbatim copy**, included so the skill works offline. It has
not been modified. If a future version is patched for compatibility, the patch must be
documented here and in the commit message, because the upstream licence requires that
changes be clearly identified.

## What the noncommercial licence permits

From the upstream `LICENSE`:

- Download, use, copy, modify and redistribute the original materials.
- Redistribution of modified versions.
- All of the above for **personal, academic, or other noncommercial** purposes.

Conditions: keep the licence and copyright notices with any copies or modified versions,
and clearly identify any changes.

## What it forbids without prior written permission

Commercial use — defined upstream as use "primarily intended for or directed toward
commercial advantage or monetary compensation". The licence names sale, paid hosting, and
incorporation into a commercial product or service as examples.

If you are a company evaluating this for paid work, **you need permission from the
Tianwen-Agent copyright holders first**. Do not treat this repository as a way around
that; the vendored copy does not change the upstream terms.

## Third-party dependencies

The engine depends on `httpx` (BSD-3-Clause) and optionally `numpy`, `scipy`, `z3-solver`
and `python-sat`, each under its own licence. The upstream licence explicitly does not
cover third-party material; those remain under their own terms. The upstream Keccak
verifier uses KeccakTools at commit `3473478` under CC0.

## Safe defaults as a design choice

The engine ships with three capabilities disabled:

- `enable_shell: false` — no local command execution.
- `enable_web_search: false` — no network literature access.
- `remote_nodes: []` — no remote compute.

This is not only a safety posture; it is what keeps a campaign auditable. A run that
cannot reach the network or spawn arbitrary subprocesses has a far smaller space of
things that can quietly go wrong.

Turn each on only when the target genuinely requires it, and preferably per run
(`--allow-shell`, `--enable-web`) rather than baked into a shared config file.

## Responsible use

This is a research instrument. Appropriate uses:

- Studying reduced-round primitives and publishing methodological findings.
- Reproducing or auditing published cryptanalytic results.
- Teaching attack construction and verification discipline.
- Testing your **own** designs and implementations for weakness.

Inappropriate uses:

- Attacking systems you do not own or have written permission to test.
- Presenting reduced-round results as breaks of deployed primitives.
- Any use that requires a commercial licence you do not hold.

## Attribution

If you build on this, cite the paper (see `research-context.md`) and link the upstream
repository. If you redistribute the skill, keep `vendor/tianwen-agent/LICENSE` intact.
