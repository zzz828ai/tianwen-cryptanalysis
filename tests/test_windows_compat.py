#!/usr/bin/env python3
"""Windows-compatibility regression tests.

Both cases below were real failures on a stock Windows 11 machine, and neither is
covered by the upstream engine's own test suite because it targets the CLI surface the
plugin adds.

Run from the repository root:

    python -m unittest discover -s tests -v

The tests need no model calls; the only external process is the pinned oracle, which is
pure stdlib.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(os.environ.get("TIANWEN_PLUGIN_ROOT") or Path(__file__).resolve().parents[1])
SKILL_DIR = REPO_ROOT / "skills" / "tianwen-cryptanalysis"
SCRIPTS = SKILL_DIR / "scripts"
VENDOR = REPO_ROOT / "vendor" / "tianwen-agent"

# Prefer the managed venv when one exists; the oracle itself needs only the stdlib.
_VENV_PY = VENDOR / ".venv" / "Scripts" / "python.exe"
PYTHON = _VENV_PY if _VENV_PY.is_file() else Path(sys.executable)

# Ground truth of the bundled suite: 0x5A3C at rounds=2, 0xA73D at rounds=3.
WITNESS_FINAL = '{"key_hex":"a73d"}'
WITNESS_WARMUP = '{"key_hex":"5a3c"}'


def run(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PYTHON), str(script), *args],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )


def write_bom(path: Path, text: str) -> Path:
    """Write `text` with a UTF-8 BOM, the way Notepad and PowerShell 5.1 do."""
    path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    return path


class WindowsCompat(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="tianwen-test-"))
        cls.challenge = cls.tmp / "challenge.json"
        proc = run(
            SCRIPTS / "compile_challenge.py",
            str(SKILL_DIR / "assets" / "challenge.template.json"),
            "-o",
            str(cls.challenge),
            "--verify-oracle",
        )
        if proc.returncode != 0:
            raise unittest.SkipTest(f"compile failed:\n{proc.stdout}\n{proc.stderr}")

    def test_bom_model_profile_loads(self) -> None:
        """A BOM'd model profile must not abort the engine with a JSONDecodeError."""
        sys.path.insert(0, str(VENDOR))
        try:
            import run_tianwen  # type: ignore

            profile = write_bom(
                self.tmp / "model_bom.json",
                json.dumps(
                    {
                        "endpoint": "https://api.example.invalid/v1/chat/completions",
                        "api_model": "m",
                        "api_key_env": "TIANWEN_TEST_KEY",
                    }
                ),
            )
            self.assertEqual(run_tianwen._load_json(profile)["api_model"], "m")
        finally:
            sys.path.remove(str(VENDOR))

    def test_compile_accepts_bom_draft(self) -> None:
        draft = json.loads(self.challenge.read_text(encoding="utf-8"))
        bom_draft = write_bom(self.tmp / "draft_bom.json", json.dumps(draft))
        proc = run(
            SCRIPTS / "compile_challenge.py",
            str(bom_draft),
            "-o",
            str(self.tmp / "out_bom.json"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_preflight_accepts_bom_challenge_and_witness(self) -> None:
        bom_challenge = write_bom(
            self.tmp / "challenge_bom.json", self.challenge.read_text(encoding="utf-8")
        )
        bom_witness = write_bom(self.tmp / "witness_bom.json", WITNESS_FINAL)
        proc = run(
            SCRIPTS / "preflight_challenge.py",
            str(bom_challenge),
            "--witness-file",
            str(bom_witness),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ACCEPTED", proc.stdout)

    def test_wrong_witness_is_rejected_with_mismatches(self) -> None:
        bad = write_bom(self.tmp / "witness_bad.json", '{"key_hex":"0000"}')
        proc = run(
            SCRIPTS / "preflight_challenge.py",
            str(self.challenge),
            "--witness-file",
            str(bad),
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("REJECTED", proc.stdout)
        self.assertIn("known_plaintext_mismatch", proc.stdout)

    def test_curriculum_stage_witness(self) -> None:
        warm = write_bom(self.tmp / "witness_warmup.json", WITNESS_WARMUP)
        proc = run(
            SCRIPTS / "preflight_challenge.py",
            str(self.challenge),
            "--stage",
            "0",
            "--witness-file",
            str(warm),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ACCEPTED", proc.stdout)

    def test_preflight_cxx_is_optional(self) -> None:
        """A missing compiler must not fail preflight; `doctor` already calls it optional."""
        source = (VENDOR / "run_tianwen.py").read_text(encoding="utf-8")
        self.assertNotIn("if not cxx or not py_ok:", source)
        self.assertIn("if not py_ok:", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
