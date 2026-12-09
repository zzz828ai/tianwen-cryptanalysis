---
name: tianwen-cryptanalysis
description: Runs oracle-certified cryptanalysis campaigns with Tianwen Agent, including post-quantum targets such as LWE and lattice instances, plus block-cipher, hash and ARX challenges. Use when asked to attack or evaluate reduced-round AES, Keccak, RIPEMD-128 or LWE problems, to design a challenge specification with acceptance criteria, to drive a multi-agent search with a pinned verifier, or to verify cryptanalytic claims before publishing them. Works with any OpenAI-compatible model profile. Covers environment setup, challenge compilation, campaign orchestration, progress monitoring, resumption, and export of verification reports.
agent_created: true
---

# Tianwen Cryptanalysis

Run cryptanalytic searches that end in a verifier decision, not a narrative. This skill
drives **Tianwen Agent (天问)**, the multi-agent cryptanalysis engine released with
*Wishful Cryptanalysis* (IACR ePrint 2026/2965): an event-driven `@lead` orchestrator
spawns specialised subagents, a SHA-256-pinned oracle certifies or rejects every
candidate, and four hard-capped memory files carry verified knowledge across waves.

The design point that matters: **nothing counts as a result until the oracle says so.**
Treat every intermediate claim as a hypothesis.

## When to use this skill

- Attacking a reduced-round primitive (AES-MMO/DM, Keccak, RIPEMD-128) or a lattice /
  LWE instance and needing an auditable record of what passed.
- Turning a research idea into a runnable challenge: spec, acceptance criteria,
  oracle, budget, curriculum ladder.
- Re-checking a third-party cryptanalytic claim by rebuilding its verification path.
- Teaching or demonstrating differential, algebraic, SAT/SMT or lattice attack workflows.

Do **not** use it for production cryptographic implementation, key management, or any
commercial deployment. The vendored engine is noncommercial-licensed — see
`references/licensing-and-scope.md`.

## Operating principles

1. **The oracle is the only judge.** A campaign is `solved` only when `oracle_passed` is
   true. A convincing write-up with no receipt is a failed campaign.
2. **Scope every claim to its instance.** A verified witness proves one instance at
   specific parameters. Never generalise it to "the primitive is broken".
3. **Spend budget deliberately.** Model calls are the scarce resource. Warm up on a
   smaller parameter set before attacking the final target.
4. **Keep negative results.** Falsified tracks belong in `memory/GRAVEYARD.md`; they stop
   the next wave from re-walking the same dead end.
5. **Stay safe by default.** Shell execution, web access and remote compute are off
   unless explicitly enabled. Enable them only on machines you control.

## Workflow

### 0. Establish the target

Pin down, before writing anything: the primitive, the exact parameter set (rounds, width,
dimensions, modulus, error bound), the attack goal, and the complexity bar that counts as
a win. If the user cannot state the acceptance criterion, the first task is to derive it
with them. Read `references/challenge-authoring.md` for the field-by-field contract.

### 1. Configure a model profile

The plugin is provider-agnostic: any OpenAI-compatible chat-completions endpoint works,
cloud or local. Copy `assets/model.template.json`, set `endpoint`, `api_model` and
`api_key_env`, export the variable named there, then point the plugin at the file:

```bash
cp skills/tianwen-cryptanalysis/assets/model.template.json model.json
export TIANWEN_MODEL_CONFIG="$PWD/model.json"
```

The model-using subcommands (`doctor`, `run`, `resume`, `serve`) also accept
`--model-config model.json`. Never write the key into the
profile. For a keyless local endpoint set `"allow_empty_key": true` instead of naming an
environment variable. There is no implicit provider fallback: the bundled upstream GLM
profile is only an example, and `doctor` rejects an unedited template while reporting
which profile it resolved.

### 2. Check the environment

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py doctor
```

This reports interpreter version, whether the vendored source is present, whether the
environment is installed, whether the scientific stack (numpy/scipy/z3/pysat) is
available, the C++ compiler, `/bin/bash` for POSIX-only execution features, the resolved
model profile and its credential, and the oracle inventory. Resolve anything that fails
before spending a model call. Missing C++ or `/bin/bash` limits optional capabilities but
does not block a default campaign; use Linux, macOS or WSL for shell execution, seeded
solver gates and RSS-guarded runs.

Install or repair the environment:

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py install              # core only
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py install --scientific # + numpy/scipy/z3/pysat
```

### 3. Compile the challenge

Write a draft JSON, then let the compiler pin the oracle and fill in defaults:

```bash
python skills/tianwen-cryptanalysis/scripts/compile_challenge.py draft.json -o challenge.json --verify-oracle
```

The compiler computes the oracle's SHA-256 (never hand-write it), resolves the script
path, merges Tianwen's safe-by-default `team` block, and with `--verify-oracle` proves the
oracle rejects an empty witness. That last check is not ceremonial: an oracle that
accepts `{}` will certify fabricated results.

> **Line endings are part of the digest.** The pinned SHA-256 is computed over the oracle's
> exact bytes, and the upstream oracle is committed with LF. A Windows checkout that
> rewrites it to CRLF silently produces `73579a4a…` instead of the correct `33945f92…`,
> and every evaluation then fails with a digest mismatch that looks like upstream breakage.
> If you see that error, run `git ls-files --eol <oracle>` before suspecting the config:
> this repo pins `vendor/tianwen-agent/**` as `-text` for exactly this reason. Compiling
> through the script below always records the digest of the bytes actually on disk, so it
> stays correct either way.

### 4. Prove the challenge is solvable

Do not skip this. A pinned oracle **ignores your specification** and recomputes expected
outputs from its own internal ground truth. If your spec's test vectors were written
independently, agents will solve the wrong instance and every submission will be rejected
forever, with no diagnostic explaining why.

```bash
python skills/tianwen-cryptanalysis/scripts/preflight_challenge.py challenge.json --witness '{"key_hex":"a73d"}'
python skills/tianwen-cryptanalysis/scripts/preflight_challenge.py challenge.json --stage 0 --witness '{"key_hex":"5a3c"}'
```

Feed it the answer you know is correct. `ACCEPTED` means the spec and oracle agree and the
target is reachable. `REJECTED` means the two disagree — fix the spec before launching.
Costs one oracle call and zero model calls. For a curriculum, test each stage with
`--stage`, since a warmup witness legitimately fails the final target.

To obtain ground truth for a bundled suite, read the oracle script and reproduce how it
derives its key, then print the reachable vectors. Never copy vectors from a README and
assume they match.

### 5. Launch the campaign

```bash
# model profile: TIANWEN_MODEL_CONFIG from step 1, or --model-config
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py run --challenge challenge.json --background
```

Useful overrides: `--model-config`, `--max-calls`, `--max-tools`, `--parallel`,
`--guidance "..."`.
Add `--allow-shell` only on a trusted machine where solver code must execute, and
`--enable-web` only when literature search is genuinely needed.

### 6. Monitor without burning context

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py status --follow
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py status <campaign_id> --json
```

`status` reads the SQLite ledger directly, so it costs no model calls. Use `--json` when
you need to branch on values programmatically. Terminal states: `solved`,
`idle_converged`, `budget_exhausted`, `stopped`.

Steer a running campaign without restarting it:

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py post <campaign_id> "@lead pivot to algebraic elimination"
```

Guidance lands on the shared board and wakes the lead, which relays it to subagents.

If the campaign stopped — budget exhausted, transport fault, or an idle team — resume it rather
than starting over. A new campaign throws away the memory files and the graveyard, which is
exactly the knowledge you paid for:

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py resume <campaign_id> --add-calls 200 --background
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py resume <campaign_id> --guidance "@lead drop the algebraic track, revisit the truncated differential"
```

`--add-calls` / `--add-tools` raise the stored ceiling; `--guidance` posts a message before the
team wakes. Both are cheaper than a fresh run at the same budget.

### 7. Export the evidence

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py report <campaign_id> -o results/report.md
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py report <campaign_id> --json -o results/report.json
```

The report states the pinned oracle, its digest, the target parameters, per-agent effort,
every verifier receipt, and an explicit scope statement. This is the artifact to cite. With
`--json` the same data is written as machine-readable JSON, which is what you want when
another tool has to read the receipts rather than a human.

### 8. Optionally watch the console

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py serve --port 8798
```

Serves Tianwen's Web Console on the loopback interface for a live board view.

## Reading the internals

Consult `references/architecture.md` when you need to reason about orchestration
semantics: wake scheduling and anti-starvation, the four-layer memory contract,
isolation modes (`standard` / `zero_import` / `clean_room`), curriculum ladders, and the
exact tool surface agents get.

Consult `references/challenge-authoring.md` when writing a spec: required fields, the
oracle wire protocol, witness schema design, budget sizing, and complexity-bar language.

For the research context — what Wishful Cryptanalysis actually claims, and why
"wishful" thinking about the oracle is the methodological core — see
`references/research-context.md`.

## Failure modes and what they mean

| Symptom | Cause | Action |
| --- | --- | --- |
| `Pinned oracle SHA-256 mismatch` | stale digest in a config | recompile with `compile_challenge.py` |
| `Missing API key` | the profile's `api_key_env` is unset | export it, or use `allow_empty_key` for a local endpoint |
| model profile rejected | placeholder or missing `endpoint`/`api_model` | copy `assets/model.template.json` and fill it in |
| `/bin/bash` not found | POSIX-only capability on native Windows | keep shell disabled, or use Linux/macOS/WSL |
| `budget_exhausted` on `max_model_calls` | target needs more search | `resume <id> --add-calls N`, or split into a curriculum |
| `idle_converged`, `oracle_passed=0` | team stalled without a win | post guidance, or `resume` with a different framing |
| `network_outage` / `quota_exhausted` | transport or quota failure | the ledger preserves the wake queue; `resume <id>` later |
| Oracle always rejects | witness schema disagrees with oracle | read the oracle's rejection reasons in the receipts |

## Guardrails

- Never report a campaign as successful without a passing oracle receipt.
- Never present a witness from an unverified run as a finding.
- Never commit API keys, `runs/`, `.venv/`, or `*.sqlite3`.
- Never enable `--allow-shell` on a shared or untrusted host.
- Respect the noncommercial licence; do not repackage the engine for commercial use.
