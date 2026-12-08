#!/usr/bin/env python3
"""Self-contained multi-family synthetic cryptanalysis benchmark oracle.

Demonstrates primitive-agnostic cryptanalysis across three distinct cryptographic families
without external dependencies:
  1. `toy_spn_key_recovery` (Block Cipher / SPN):
     16-bit PRESENT-S-box + bit-permutation Toy SPN (`rounds` in {2, 3}), recovering the
     16-bit master key `key_hex` from deterministic known plaintext-ciphertext pairs.
  2. `toy_arx_collision` (Hash / ARX Compression Function):
     32-bit 4-round Toy Davies-Meyer ARX compression `H_r(m) = E_m(IV) ^ IV`, certifying two
     distinct 32-bit message blocks `m1_hex != m2_hex` producing the same 32-bit digest.
  3. `toy_lwe_secret` (Lattice / Algebraic Public-Key):
     Small-modulus Toy LWE system `b = A s + e (mod q)` (`n=6, m=12, q=97, e in {-1,0,1}`),
     certifying the secret vector `secret` in `Z_q^n`.
"""

from __future__ import annotations

import json
import sys


# --- Family 1: 16-bit Toy SPN Block Cipher ---
_SBOX4 = (0xC, 0x5, 0x6, 0xB, 0x9, 0x0, 0xA, 0xD, 0x3, 0xE, 0xF, 0x8, 0x4, 0x7, 0x1, 0x2)
_PERM16 = (0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15)


def _spn_sbox_layer(state: int) -> int:
    return (
        _SBOX4[state & 0xF]
        | (_SBOX4[(state >> 4) & 0xF] << 4)
        | (_SBOX4[(state >> 8) & 0xF] << 8)
        | (_SBOX4[(state >> 12) & 0xF] << 12)
    )


def _spn_perm_layer(state: int) -> int:
    out = 0
    for i, dst in enumerate(_PERM16):
        if (state >> i) & 1:
            out |= 1 << dst
    return out


def _spn_round_key(master_key: int, r: int) -> int:
    rot = ((master_key << (5 * r)) | (master_key >> (16 - (5 * r) % 16))) & 0xFFFF
    return (rot ^ (0x1111 * r)) & 0xFFFF


def toy_spn_encrypt(pt: int, master_key: int, rounds: int) -> int:
    st = pt & 0xFFFF
    for r in range(rounds):
        st ^= _spn_round_key(master_key, r)
        st = _spn_sbox_layer(st)
        if r < rounds - 1:
            st = _spn_perm_layer(st)
    st ^= _spn_round_key(master_key, rounds)
    return st & 0xFFFF


def _verify_spn(params: dict, out: dict) -> dict:
    rounds = int(params.get("rounds", 3))
    secret_key = 0x5A3C if rounds == 2 else 0xA73D
    pts = [0x0123, 0x4567, 0x89AB, 0xCDEF]
    kp_pairs = [(p, toy_spn_encrypt(p, secret_key, rounds)) for p in pts]
    raw_k = str(out.get("key_hex") or "").strip().lower()
    mismatches: list[str] = []
    if len(raw_k) != 4 or any(c not in "0123456789abcdef" for c in raw_k):
        mismatches.append("invalid_key_hex_format")
        cand = -1
    else:
        cand = int(raw_k, 16)
        for p, expected_c in kp_pairs:
            if toy_spn_encrypt(p, cand, rounds) != expected_c:
                mismatches.append("known_plaintext_mismatch")
                break
    return {
        "passed": len(mismatches) == 0,
        "mismatches": mismatches,
        "family": "toy_spn_key_recovery",
        "rounds": rounds,
        "pairs_checked": len(kp_pairs),
    }


# --- Family 2: 32-bit Toy ARX Compression Function ---
def _rotl16(x: int, r: int) -> int:
    return (((x << r) & 0xFFFF) | (x >> (16 - r))) & 0xFFFF


def toy_arx_compress(msg32: int, rounds: int = 4) -> int:
    iv_l, iv_r = 0x6A09, 0xE667
    a, b = iv_l, iv_r
    m0 = (msg32 >> 16) & 0xFFFF
    m1 = msg32 & 0xFFFF
    for r in range(rounds):
        mk = m0 if (r % 2 == 0) else m1
        a = (a + b + mk) & 0xFFFF
        b = _rotl16(b ^ a, 5 if (r % 2 == 0) else 9)
    return (((a ^ iv_l) << 16) | (b ^ iv_r)) & 0xFFFFFFFF


def _verify_arx(params: dict, out: dict) -> dict:
    rounds = int(params.get("rounds", 4))
    m1_s = str(out.get("m1_hex") or "").strip().lower()
    m2_s = str(out.get("m2_hex") or "").strip().lower()
    mismatches: list[str] = []
    if len(m1_s) != 8 or len(m2_s) != 8 or any(c not in "0123456789abcdef" for c in m1_s + m2_s):
        mismatches.append("invalid_hex_format")
        return {"passed": False, "mismatches": mismatches, "family": "toy_arx_collision", "rounds": rounds}
    m1, m2 = int(m1_s, 16), int(m2_s, 16)
    if m1 == m2:
        mismatches.append("distinct_messages_required")
    h1 = toy_arx_compress(m1, rounds=rounds)
    h2 = toy_arx_compress(m2, rounds=rounds)
    if h1 != h2:
        mismatches.append("digest_mismatch")
    return {
        "passed": len(mismatches) == 0,
        "mismatches": mismatches,
        "family": "toy_arx_collision",
        "rounds": rounds,
        "digest_hex": f"{h1:08x}",
    }


# --- Family 3: Small-Modulus Toy Lattice LWE Secret Recovery ---
_LWE_Q = 97
_LWE_S = (14, 52, 83, 7, 61, 29)
_LWE_E = (1, -1, 0, 1, 0, -1, 1, 0, -1, 1, -1, 0)
_LWE_A = tuple(
    tuple(((17 * (i + 1) + 31 * (j + 2) + (i * j * 7)) % _LWE_Q) for j in range(6))
    for i in range(12)
)
_LWE_B = tuple(
    (sum(_LWE_A[i][j] * _LWE_S[j] for j in range(6)) + _LWE_E[i]) % _LWE_Q
    for i in range(12)
)


def _verify_lwe(params: dict, out: dict) -> dict:
    raw_s = out.get("secret")
    mismatches: list[str] = []
    if not isinstance(raw_s, list) or len(raw_s) != 6:
        mismatches.append("invalid_secret_vector_length")
        return {"passed": False, "mismatches": mismatches, "family": "toy_lwe_secret"}
    try:
        vec = [int(x) % _LWE_Q for x in raw_s]
    except Exception:
        return {"passed": False, "mismatches": ["non_integer_secret"], "family": "toy_lwe_secret"}
    max_err = 0
    for i in range(12):
        diff = (_LWE_B[i] - sum(_LWE_A[i][j] * vec[j] for j in range(6))) % _LWE_Q
        signed = diff - _LWE_Q if diff > _LWE_Q // 2 else diff
        max_err = max(max_err, abs(signed))
        if abs(signed) > 1:
            mismatches.append("lwe_error_bound_exceeded")
            break
    return {
        "passed": len(mismatches) == 0,
        "mismatches": mismatches,
        "family": "toy_lwe_secret",
        "max_inf_norm_error": max_err,
    }


def main() -> None:
    with open("/input/spec.json", "r", encoding="utf-8") as f:
        spec = json.load(f)
    params = (spec.get("target") or {}).get("parameters") or {}
    out = spec.get("execution_output") or {}
    family = str(params.get("family") or "toy_spn_key_recovery").strip().lower()
    if family == "toy_spn_key_recovery":
        res = _verify_spn(params, out)
    elif family == "toy_arx_collision":
        res = _verify_arx(params, out)
    elif family == "toy_lwe_secret":
        res = _verify_lwe(params, out)
    else:
        res = {"passed": False, "mismatches": [f"unknown_family_{family}"]}
    print(json.dumps(res))


if __name__ == "__main__":
    main()
    sys.exit(0)
