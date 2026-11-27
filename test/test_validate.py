#!/usr/bin/env python3
"""
Tests for risset.json validation

These are pure-python tests: no csound installation or network access is
required.
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import risset


def check(condition: bool, message: str) -> int:
    if not condition:
        print(f"ERROR: {message}", file=sys.stderr)
        return 1
    return 0


BASE = {
    "name": "demo",
    "version": "1.0.0",
    "opcodes": [],
    "short_description": "a demo plugin",
    "author": "Jane Doe",
    "email": "jane@example.com",
    "license": "BSD",
    "repository": "https://example.com/demo",
    "binaries": [
        {"platform": "linux-x86_64", "url": "libdemo.so", "csound_version": ">=7.0"},
    ],
}


def _validate(tmp: Path, manifest: dict) -> str:
    root = Path(tmp) / "plugin"
    (root / "doc").mkdir(parents=True, exist_ok=True)
    path = root / "risset.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return risset.validate_definition(str(path))


def test_valid() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        errors += check(_validate(Path(tmp), BASE) == '', "a valid manifest should validate")
    return errors


def test_missing_keys_reported_once() -> int:
    errors = 0
    manifest = {k: v for k, v in BASE.items() if k != "short_description"}
    with tempfile.TemporaryDirectory() as tmp:
        msg = _validate(Path(tmp), manifest)
        errors += check("Key 'short_description' not found" in msg,
                        "a missing key should be reported")
        errors += check(msg.count("Key 'short_description' not found") == 1,
                        "a missing key should not be reported more than once")
    return errors


def test_invalid_fields() -> int:
    errors = 0
    cases = [
        (dict(BASE, version="1.x"), "Version parts must be integers"),
        (dict(BASE, opcodes=[1]), "Invalid opcode list"),
        (dict(BASE, binaries=[{"platform": "amiga", "url": "x.so", "csound_version": ">=7.0"}]),
         "Invalid platform"),
        (dict(BASE, binaries=[{"platform": "linux-x86_64", "url": "x.zip", "csound_version": ">=7.0"}]),
         "an `extractpath` key is needed"),
        (dict(BASE, binaries=[{"platform": "linux-x86_64", "url": "x.so", "csound_version": "abc"}]),
         "Invalid version in 'csound_version'"),
        (dict(BASE, binaries=[{"platform": "linux-x86_64", "url": "x.so",
                               "csound_version": ">=6.0<7.0"}]),
         "Csound 6 is no longer supported"),
    ]
    for manifest, expected in cases:
        with tempfile.TemporaryDirectory() as tmp:
            msg = _validate(Path(tmp), manifest)
            errors += check(expected in msg, f"expected '{expected}' in validation error, got: {msg}")
    return errors


def test_missing_file() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        msg = risset.validate_definition(str(Path(tmp) / "does-not-exist.json"))
        errors += check("not found" in msg, "a missing file should be reported")
    return errors


def main() -> int:
    errors = test_valid() + test_missing_keys_reported_once() + test_invalid_fields() + test_missing_file()
    if errors:
        print(f"{errors} test(s) failed", file=sys.stderr)
        return 1
    print("OK: validation tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
