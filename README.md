# tianwen-cryptanalysis

A WorkBuddy / CodeBuddy **skill** that drives oracle-certified cryptanalysis campaigns
with [Tianwen Agent (天问)](https://github.com/DayanCryptoLab/WishfulCryptanalysis), the
multi-agent cryptanalysis engine released with
*Do Alice and Bob Dream of the Oracle? Wishful Cryptanalysis*
(IACR ePrint 2026/2965).

The premise is narrow and worth stating plainly: **a cryptanalytic claim is only a claim
until a pinned verifier accepts it.** This skill exists to run that loop end to end —
compile a challenge with explicit acceptance criteria, launch a team of agents against it,
watch them work without burning context, and export an auditable record of exactly what
passed and what did not.

## What it gives you

| Capability | How |
| --- | --- |
| Environment bootstrap | managed venv over the vendored engine, dependency probing |
| Challenge compilation | computes oracle SHA-256, merges safe defaults, validates the contract |
| Solvability proof | submits a known-good witness so you never launch an unsolvable target |
| Campaign orchestration | foreground or detached runs with budget and permission overrides |
| Zero-cost monitoring | reads the SQLite ledger directly; no model calls |
| Mid-run steering | operator guidance delivered to the running team |
| Evidence export | markdown/JSON report with receipts, effort and a scope statement |
| Oracle auditing | proves every bundled oracle rejects an empty witness |

## Install as a skill

Copy `skill/` into your skills directory:

```bash
# user scope (all projects)
cp -r skill ~/.workbuddy/skills/tianwen-cryptanalysis

# or project scope
mkdir -p .workbuddy/skills && cp -r skill .workbuddy/skills/tianwen-cryptanalysis
```

Then ask for something in its trigger range, e.g. *"set up a Tianwen campaign against the
3-round toy SPN and show me the verification report"*.

## Quick start

```bash
# 1. environment
python skill/scripts/tianwen_ctl.py install

# 2. check everything
export ZHIPU_API_KEY='...'
python skill/scripts/tianwen_ctl.py doctor

# 3. compile the example challenge (sha256 pinned automatically)
python skill/scripts/compile_challenge.py \
    skill/assets/challenge.template.json -o challenge.json --verify-oracle

# 4. prove it is solvable before spending budget
python skill/scripts/preflight_challenge.py challenge.json --witness '{"key_hex":"a73d"}'

# 5. run and watch
python skill/scripts/tianwen_ctl.py run --challenge challenge.json --background
python skill/scripts/tianwen_ctl.py status --follow

# 6. export the evidence
python skill/scripts/tianwen_ctl.py report <campaign_id> -o results/report.md
```

## Layout

```
skill/
├── SKILL.md                        the skill contract and workflow
├── assets/challenge.template.json  working challenge, verified solvable
├── references/
│   ├── architecture.md             orchestration, memory, isolation, tools
│   ├── challenge-authoring.md      field contract and the oracle wire protocol
│   ├── research-context.md         what the method claims, and what it does not
│   └── licensing-and-scope.md      the two licences, and responsible use
└── scripts/
    ├── tianwen_ctl.py              doctor / install / run / status / post / report / serve
    ├── compile_challenge.py        draft -> pinned, validated challenge
    └── preflight_challenge.py      prove solvability with a known-good witness
vendor/tianwen-agent/               verbatim upstream engine (noncommercial licence)
```

## Two things that will otherwise waste your time

**The bundled configs are broken out of the box.** All three under
`vendor/tianwen-agent/configs/challenges/` pin `33945f92…` while the oracle file hashes to
`73579a4a…`. Tianwen re-hashes on every evaluation, so they fail before the first model
call. `compile_challenge.py` recomputes the digest; use it instead of the raw configs.

**The oracle does not read your specification.** It recomputes expected outputs from its
own internal ground truth. Spec vectors written independently of that ground truth produce
a campaign where every submission is rejected and nothing explains why.
`preflight_challenge.py` catches this in one call.

## Scope

This is a research instrument for reduced-round and parameterised cryptanalysis. It is not
a tool for attacking production systems, and its results are always scoped to one instance
at one parameter set. The aggregated project results — 7-round AES-128-MMO semi-free-start
collisions, 6-round Keccak-800 collisions, a 477-bit 200-bit Keccak preimage — are
**reduced-round** findings, not breaks of the deployed primitives, and none of them
constitutes a post-quantum break. See `skill/references/research-context.md`.

## Licensing

Two licences apply, and they are not interchangeable:

- `vendor/tianwen-agent/**` — **Tianwen-Agent Noncommercial License**, © Tianwen-Agent
  Contributors. Personal, academic and other noncommercial use; commercial use requires
  prior written permission. Reproduced verbatim, unmodified, with its `LICENSE` intact.
- `skill/**` — MIT.

Read `skill/references/licensing-and-scope.md` before any commercial use. The vendored copy
does not grant rights the upstream licence withholds.

## Citation

```bibtex
@misc{cryptoeprint:2026/2965,
      author = {Guoxiao Liu and Keting Jia and Hongbo Yu and Zongyue Wang and
                Tianshuo Cong and Junfeng Fan and Anyu Wang and Xiaoyun Wang},
      title = {Do Alice and Bob Dream of the Oracle? Wishful Cryptanalysis},
      howpublished = {Cryptology {ePrint} Archive, Paper 2026/2965},
      year = {2026},
      url = {https://eprint.iacr.org/2026/2965}
}
```

- Project site: <https://dayancryptolab.github.io/WishfulCryptanalysis/>
- Upstream: <https://github.com/DayanCryptoLab/WishfulCryptanalysis>
