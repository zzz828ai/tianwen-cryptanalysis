# Research context

This engine ships with *Do Alice and Bob Dream of the Oracle? Wishful Cryptanalysis*
(IACR ePrint 2026/2965), from the Dayan (大衍) Cryptography Lab at Tsinghua University.
Understanding the method matters, because it determines what the engine is good at and
what a result does and does not prove.

## The framing

Classical cryptanalysis proceeds by trying a technique and reporting what it reaches.
Wishful cryptanalysis inverts that: **state the oracle you wish you had, then work out
what that oracle would have to be able to do — and whether that is achievable.**

This is a productive reframing rather than wordplay. Inverting a round function is the
hard part of a differential or algebraic attack; but an oracle that inverts is exactly a
decryption function. Framing the problem as "what would this oracle need to know, and
what structure would supply it" turns an open-ended search into a constraint-satisfaction
problem over the target's state. The resulting attacks are "wishful" in the sense that
they are constructed backwards from an imagined capability, then discharged by finding
that the capability exists in the target's algebraic structure.

## What the project reports

The published records cover reduced-round AES and Keccak, with verification fixtures
bundled in this repository's upstream:

| Result | Reported reach |
| --- | --- |
| AES-128-MMO semi-free-start collisions | 7 rounds |
| AES-128-MMO fixed-IV collision | 6 rounds |
| AES-128-DM semi-free-start collision | 6 rounds |
| Keccak, 800-bit state, official collision leaderboard | 6 rounds |
| Keccak, 200-bit contest preimage | 477 bits, down from a published 517-bit solution |

Each entry is backed by fixtures under `hash-challenge/`, `hash-challenge-Preimage/`,
`aes-challenge/` and `ripemd128-sfs/` in the upstream repository, each with a manifest and
independent verification script. The upstream README lists the exact fixture IDs
(`2A-1`, `b800-6r-s14`, `b1600-5r-start73-preimage`, and so on) so a third party can
re-derive every number.

**These are reduced-round results.** They are not breaks of full AES or full Keccak, and
the project does not claim otherwise. The value is methodological: the technique reaches
rounds that prior structural framings did not.

## Why this is not a post-quantum break

Lattice and code-based schemes are considered post-quantum because no known quantum
algorithm reduces their security below classical levels the way Shor's algorithm does for
factoring and discrete logarithms. Nothing here changes that.

What the engine's LWE example actually demonstrates is a **modelling pipeline**: given an
LWE instance, express secret recovery as a constraint problem with an error bound and
solve it. On the bundled toy instance (`n = 6`, `m = 12`, `q = 97`, `||e||_inf <= 1`) this
is trivially tractable — the parameters are chosen for pedagogy, not for security. Running
it teaches the workflow; it says nothing about any deployed parameter set.

If you evaluate a real post-quantum parameter set, be explicit that the result is about
that instance, and expect the honest answer to be either "no witness within budget" or
"the small parameter regime is tractable, the deployed one is not".

## What this engine is genuinely good for

- **Method transfer.** Differential, algebraic, SAT/SMT and lattice framing applied to a
  target, with the framing search parallelised across agents that do not share blind spots.
- **Verification discipline.** Every claim lands on a pinned oracle. This is the harder
  half of cryptanalytic work and the reason most claims do not survive review.
- **Negative results with evidence.** Falsified tracks are recorded, not discarded, so
  "this approach does not reach round N" becomes a citable statement.
- **Reproduction.** Fixtures and manifests mean an outsider can rebuild the check.

## What it is not

- Not a tool for breaking production systems.
- Not a substitute for a cryptographer's judgement about which framings are worth trying.
- Not evidence that any deployed primitive or post-quantum scheme is insecure.
- Not a source of results without a passing receipt.

## Reading a claim from this system

Demand four things before accepting anything:

1. **The exact instance** — rounds, width, dimension, modulus, error bound.
2. **The oracle digest** — which verifier judged it, at which version.
3. **The receipt** — a `passed: true` entry with the witness that produced it.
4. **The scope statement** — what the witness does *not* generalise to.

Missing any of the four, treat the claim as a hypothesis. This is the same standard the
engine applies to its own agents, and it should apply to the engine's own output too.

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

Project site: `https://dayancryptolab.github.io/WishfulCryptanalysis/`
Upstream repository: `https://github.com/DayanCryptoLab/WishfulCryptanalysis`
