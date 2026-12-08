# Challenge authoring

A challenge is the contract between the operator and the engine. Everything the
specialists will be told, everything they are allowed to submit, and the exact predicate
that decides whether they won live in one JSON document.

Compile every challenge through `scripts/compile_challenge.py`. Hand-editing a
compiled config is a good way to desynchronise the oracle digest from the oracle file.

## Top-level fields

| Field | Required | Purpose |
| --- | --- | --- |
| `challenge_id` | yes | Stable slug. Also seeds the campaign title. |
| `title` | yes | One line shown on the board and in reports. |
| `target_complexity` | strongly yes | Full sentence stating the complexity bar. Specialists read this. |
| `target_complexity_short` | recommended | Compact bar such as `< 2^12`; used in prompts and reports. |
| `oracle` | yes | The judge. See below. |
| `specification_markdown` | yes | Written verbatim to `shared/CHALLENGE.md`, injected into every agent's prompt. |
| `curriculum` | optional | Staged warmup ladder. |
| `compute` | optional | Local memory guardrails and remote nodes. |
| `team` | optional | Budget, parallelism, orchestration, permissions. |

## The oracle block

```json
"oracle": {
  "script_path": "oracles/toy_crypto_suite_oracle.py",
  "sha256": "<computed by compile_challenge.py — never hand-write>",
  "parameters": { "family": "toy_spn_key_recovery", "rounds": 3 },
  "witness_schema": {
    "key_hex": "4-char lowercase hex string for the recovered 16-bit master key"
  }
}
```

Three rules govern this block.

**The digest is the integrity boundary.** Tianwen re-hashes the script on every single
evaluation and aborts the campaign if it drifts. This is what stops a subagent from
"fixing" the verifier to make its own result pass. Never edit an oracle mid-campaign
without treating the campaign as invalidated.

**`witness_schema` is prose, not a validator.** It is injected into prompts so agents
know what shape to submit. Correctness is enforced only by the oracle script. Write it
precisely, including encoding, case and length, because a schema that disagrees with the
script produces campaigns where every submission is rejected for formatting.

**`parameters` are passed through verbatim.** The runner sends
`{"target": {"parameters": ...}, "execution_output": <witness>}` to the script. The
script decides how to interpret them. Parameters are also what the verifier reports back,
so put the discriminating values here (rounds, width, dimension) rather than burying them
in `challenge_id`.

### Oracle wire protocol

A compliant oracle is a standalone script that reads `/input/spec.json` and prints one
JSON object to stdout:

```python
def main() -> None:
    with open("/input/spec.json", "r", encoding="utf-8") as fh:
        spec = json.load(fh)
    params = (spec.get("target") or {}).get("parameters") or {}
    witness = spec.get("execution_output") or {}
    result = verify(params, witness)
    print(json.dumps(result))
```

`/input/spec.json` never exists on disk. Tianwen runs the oracle through a shim that
intercepts that exact path and redirects it to a temp file, which is why hand-rolled
callers must reuse `tianwen_agent.oracle.PinnedOracle` rather than invoking the script
directly. The result object must contain:

- `passed`: strict boolean
- `mismatches`: non-empty list of strings when `passed` is false
- optional diagnostics: error norms, round counts, timings

The contract that matters: **`evaluate({})` must return `passed: false` with
non-empty `mismatches`.** An oracle that passes an empty witness certifies fabricated
work. Both `doctor-oracles` and `compile_challenge.py --verify-oracle` enforce this.

## Specification markdown

This text is the specialists' entire view of the problem. It is worth writing carefully.

Include: the primitive and its exact parameters; every constant needed to reconstruct
the instance, inline and unambiguous; the goal; the acceptance predicate restated in
prose; and the safety note if shell execution is disabled.

Exclude: the answer; the intended attack path; anything you would not want an
independent verifier to read. For a genuinely double-blind setup, keep solution-bearing
hints out of this file entirely, since `clean_room` agents see only this document plus
curated memory.

Bit-ordering and endianness conventions are the single most common source of false
negatives. State them explicitly.

> **Critical: the oracle ignores your test vectors.**
>
> A pinned oracle does not read `specification_markdown`. It holds its own ground truth
> (for the bundled suite, a hard-coded secret key) and recomputes the expected outputs
> itself. The instance description in your spec therefore must be *derived from the
> oracle's actual behaviour*, not written independently and hoped to agree.
>
> If the spec states `('0123','3cf0')` but the oracle's internal key produces
> `('0123','1b44')`, every agent will solve the wrong instance and every submission will
> be rejected forever — with no error message explaining why. Derive the vectors by
> running the oracle's own primitives, then paste them into the spec.
>
> Verify this before launching: pick the ground-truth witness, run it through
> `verify_oracle`, and confirm `passed: true`. If the true answer is rejected, your spec
> and your oracle disagree.

Order of operations that avoids this trap:

1. Read the oracle script and find how it derives ground truth.
2. Reproduce that derivation independently and print the instance parameters and vectors.
3. Write the spec using those printed values.
4. Submit the ground-truth witness through `verify_oracle` to confirm acceptance.
5. Then launch the campaign.

Step 4 is cheap — one oracle call, zero model calls — and it is the only thing that
proves the challenge is solvable at all.

## Curriculum ladders

A curriculum runs the same family at escalating difficulty, capping the budget each
warmup stage may consume:

```json
"curriculum": {
  "enabled": true,
  "stages": [
    {
      "id": "stage_2r",
      "label": "2-Round Warmup",
      "oracle_parameters": { "family": "toy_spn_key_recovery", "rounds": 2 },
      "max_model_calls_share": 0.35,
      "goal_note": "Recover the 2-round key and certify via verify_oracle."
    },
    {
      "id": "stage_3r",
      "label": "3-Round Target (< 2^12)",
      "oracle_parameters": { "family": "toy_spn_key_recovery", "rounds": 3 },
      "is_final": true,
      "goal_note": "Recover the 3-round key strictly below exhaustive search."
    }
  ]
}
```

Requirements: exactly one stage carries `is_final: true`; every stage has `id`, `label`
and `oracle_parameters`; warmup stages should set `max_model_calls_share` so they cannot
eat the final target's budget. When a warmup cap is reached the coordinator advances
automatically and tells the team to distil verified primitives into memory and pivot.

Use a curriculum when the final target is hard enough that a cold start would burn the
whole budget probing. Verified warmup primitives measurably raise the final stage's odds.

## Team block and budget sizing

Defaults applied by the compiler:

| Key | Default | Meaning |
| --- | --- | --- |
| `orchestration` | `lead` | Event-driven lead orchestration |
| `parallel` | `3` | Concurrent worker slots |
| `max_active_subagents` | `5` | Simultaneous live specialists |
| `max_model_calls` | `60` | Hard model-call ceiling |
| `max_tool_calls` | `200` | Hard tool-call ceiling |
| `max_wall_seconds` | `1800` | Wall-clock ceiling |
| `lead_max_turns_per_wake` | `12` | Turns per lead wake |
| `enable_shell` | `false` | Local command execution |
| `enable_web_search` | `false` | Literature search and fetch |

Sizing guidance:

- **Toy / synthetic targets**: 60–150 model calls, 30 minutes. Enough to explore.
- **Reduced-round research targets**: 400–1200 calls, several hours; raise `parallel` to
  4–6 and `max_active_subagents` to 6–8 so orthogonal framings run concurrently.
- **Anything expecting long solver runs**: raise `max_wall_seconds`; budget is measured in
  calls, not seconds, so a single long `run_shell` does not consume model budget.

Undersizing is the most common operator error. A campaign that dies at
`budget_exhausted` with `oracle_passed=0` usually needed two to three times the calls, or
a curriculum that front-loads an easier instance. Resuming is cheap — the ledger keeps
the board, memory and wake queue — so start moderate and top up with `--add-calls`.

## Permissions

`enable_shell` and `enable_web_search` are off by default and should stay off unless the
target genuinely requires them. Shell access runs under a sanitised environment with
forbidden-pattern filtering and an RSS watchdog, but it is still command execution on your
machine. Enable it per run with `--allow-shell` rather than baking it into a config you
might share.

## Checklist before launching

- [ ] Acceptance criterion is a single falsifiable predicate.
- [ ] Oracle rejects an empty witness (proven, not assumed).
- [ ] Witness schema matches what the oracle actually parses — encoding, case, length.
- [ ] Bit ordering and endianness stated explicitly.
- [ ] Budget at least 2x the expected need.
- [ ] `specification_markdown` leaks no answer.
- [ ] Permissions are the minimum the target needs.
