#!/usr/bin/env python3
"""
Tests for csound version detection without loading the library.

These are pure-python tests: no csound installation is required. They check
that the version can be determined from the installation metadata when
``ctypes`` (and therefore libffi) cannot be imported.
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import getcsound
from getcsound import CsoundInstallation

import risset


def check(condition: bool, message: str) -> int:
    if not condition:
        print(f"ERROR: {message}", file=sys.stderr)
        return 1
    return 0


_MISSING = object()


def test_version_from_path() -> int:
    """The version is read from the library/plugin path"""
    errors = 0
    cases = [
        # Linux soname (libcsound64.so.<major>.<minor>)
        ("/home/x/.local/csound/libcsound64.so.7.0", None, (7, 0)),
        ("/home/x/.local/csound/libcsound64.so.7.1", None, (7, 1)),
        ("/usr/local/lib/libcsound64.so.7.0", None, (7, 0)),
        # macOS framework version directory
        ("/Applications/Csound/CsoundLib64.framework/Versions/7.0/CsoundLib64",
         None, (7, 0)),
        # the library name is unversioned, the plugin dir carries the version
        ("/usr/lib/libcsound64.so", "/usr/local/lib/csound/plugins64-7.0", (7, 0)),
        ("/home/x/.local/csound/libcsound64.so",
         "/home/x/.local/lib/csound/7.0/plugins64", (7, 0)),
    ]
    for libpath, plugindir, expected in cases:
        installation = CsoundInstallation(
            Path(libpath), Path(plugindir) if plugindir is not None else None)
        got = risset._csoundlib_version_from_path(installation)
        errors += check(got == expected,
                        f"version from {libpath!r} / {plugindir!r} = {got}, "
                        f"expected {expected}")
    return errors


def test_version_from_embedded_string() -> int:
    """On Windows the DLL name has no minor version; the embedded string does"""
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        # a windows dll: the name only says "7", the embedded default plugin
        # directory string carries the full version
        dll = Path(tmp) / "csound7_64.dll"
        dll.write_bytes(b'\x00\x00csound/7.0/plugins64\x00\x00')
        got = risset._csoundlib_version_from_path(CsoundInstallation(dll))
        errors += check(got == (7, 0), f"embedded version = {got}, expected (7, 0)")

        # the legacy csound64.dll name has no version at all
        legacy = Path(tmp) / "csound64.dll"
        legacy.write_bytes(b'\x00\x00csound\\7.1\\plugins64\x00\x00')
        got = risset._csoundlib_version_from_path(CsoundInstallation(legacy))
        errors += check(got == (7, 1), f"legacy dll version = {got}, expected (7, 1)")

        # without any version information only the major version is known
        bare = Path(tmp) / "csound7_64.dll"
        bare.write_bytes(b'\x00\x00\x00\x00')
        got = risset._csoundlib_version_from_path(CsoundInstallation(bare))
        errors += check(got == (7, 0), f"windows fallback version = {got}, expected (7, 0)")

        # csound64.dll alone does not even name the major version
        bare_legacy = Path(tmp) / "csound64.dll"
        bare_legacy.write_bytes(b'\x00\x00\x00\x00')
        got = risset._csoundlib_version_from_path(CsoundInstallation(bare_legacy))
        errors += check(got is None, f"version of csound64.dll = {got}, expected None")

        # nothing to go by at all
        unknown = Path(tmp) / "libcsound64.so"
        unknown.write_bytes(b'\x00\x00\x00\x00')
        got = risset._csoundlib_version_from_path(CsoundInstallation(unknown))
        errors += check(got is None, f"unknown version = {got}, expected None")
    return errors


def _call_without_ctypes(installation: CsoundInstallation) -> tuple:
    """
    Call _csoundlib_version with ``import ctypes`` forced to raise ImportError

    Returns (version, exception), with version None if it raised.
    """
    original_find = getcsound.find_csound
    original_ctypes = sys.modules.get('ctypes', _MISSING)
    saved_env = {key: os.environ.get(key)
                 for key in ("LIBCSOUND_VERSION", "LIBCSOUNDPATH", "OPCODE7DIR64")}
    result: tuple = (None, None)
    getcsound.find_csound = lambda: installation
    # this test is about querying the library, not about the env override
    os.environ.pop("LIBCSOUND_VERSION", None)
    # a module set to None makes "import ctypes" raise ImportError, which is
    # what happens when libffi cannot be loaded
    sys.modules['ctypes'] = None
    try:
        try:
            result = (risset._csoundlib_version(), None)
        except Exception as e:  # noqa: BLE001 - the test checks the type itself
            result = (None, e)
    finally:
        getcsound.find_csound = original_find
        if original_ctypes is _MISSING:
            del sys.modules['ctypes']
        else:
            sys.modules['ctypes'] = original_ctypes
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return result


def test_ctypes_import_error_fallback() -> int:
    """A broken libffi must not hide an installed csound"""
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        libpath = Path(tmp) / "libcsound64.so.7.2"
        libpath.write_bytes(b'')
        installation = CsoundInstallation(libpath)
        version, error = _call_without_ctypes(installation)
        errors += check(error is None,
                        f"_csoundlib_version raised {error!r} although the "
                        f"version could be read from the path")
        errors += check(version == (7, 2), f"version = {version}, expected (7, 2)")

        # if no version can be determined either, the error is reported
        unknown = Path(tmp) / "libcsound64.so"
        unknown.write_bytes(b'')
        version, error = _call_without_ctypes(CsoundInstallation(unknown))
        errors += check(isinstance(error, ImportError),
                        f"_csoundlib_version should raise ImportError, got {error!r}")
        errors += check(version is None, f"version = {version}, expected None")
    return errors


def test_version_from_env() -> int:
    """LIBCSOUND_VERSION preempts locating and querying libcsound"""
    errors = 0
    original_find = getcsound.find_csound
    saved_env = {key: os.environ.get(key)
                 for key in ("LIBCSOUND_VERSION", "LIBCSOUNDPATH", "OPCODE7DIR64")}
    calls = []

    def find_csound_must_not_be_called():
        calls.append(True)
        raise AssertionError("find_csound() must not be called")

    getcsound.find_csound = find_csound_must_not_be_called

    def version_with_env(value: str | None) -> tuple:
        if value is None:
            os.environ.pop("LIBCSOUND_VERSION", None)
        else:
            os.environ["LIBCSOUND_VERSION"] = value
        try:
            return risset._csoundlib_version(), None
        except Exception as e:  # noqa: BLE001 - the test checks the type itself
            return None, e

    try:
        cases = [
            ("7.0", (7, 0)),
            ("7.1", (7, 1)),
            ("7.1.2", (7, 1)),   # patch component is ignored
            (" 7.2 ", (7, 2)),   # surrounding whitespace is ignored
            ("7", (7, 0)),
        ]
        for value, expected in cases:
            got, error = version_with_env(value)
            errors += check(error is None,
                            f"LIBCSOUND_VERSION={value!r} raised {error!r}")
            errors += check(got == expected,
                            f"LIBCSOUND_VERSION={value!r} = {got}, expected {expected}")

        got, error = version_with_env("6.18")
        errors += check(isinstance(error, ImportError),
                        f"LIBCSOUND_VERSION=6.18 should raise ImportError, got {error!r}")
        errors += check("Csound 6" in str(error),
                        f"unexpected error for Csound 6: {error!r}")

        got, error = version_with_env("banana")
        errors += check(isinstance(error, ImportError),
                        f"an invalid LIBCSOUND_VERSION should raise ImportError, got {error!r}")
        errors += check("LIBCSOUND_VERSION" in str(error),
                        f"the error should name the variable: {error!r}")

        errors += check(not calls,
                        f"find_csound() was called {len(calls)} time(s) although "
                        f"LIBCSOUND_VERSION was set")

        # an empty value means "unset", so normal detection runs
        getcsound.find_csound = lambda: None
        got, error = version_with_env("")
        errors += check(isinstance(error, ImportError),
                        f"an empty LIBCSOUND_VERSION should be ignored, got {got!r}")
        errors += check("Csound was not found" in str(error),
                        f"an empty LIBCSOUND_VERSION should fall through: {error!r}")
    finally:
        getcsound.find_csound = original_find
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return errors


def main() -> int:
    errors = (test_version_from_path() + test_version_from_embedded_string()
              + test_ctypes_import_error_fallback() + test_version_from_env())
    if errors:
        print(f"{errors} test(s) failed", file=sys.stderr)
        return 1
    print("OK: csound version detection tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
