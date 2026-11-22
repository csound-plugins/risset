#!/usr/bin/env python3
"""
Test risset used as a module.

This checks that, within a single interpreter session, we can

1. import risset and build an index
2. detect that a plugin is not installed
3. install that plugin
4. detect that the plugin is now installed, without restarting the interpreter
5. render a csd using an opcode provided by the plugin (via the Csound API)

Requires csound 7 to be installed (see ``python -m risset csound install``).
"""

import ctypes
import re
import sys
import tempfile
from pathlib import Path

import risset

risset._session.debug = True


def _load_csound() -> ctypes.CDLL:
    """
    Locate Csound with getcsound and load its shared library with ctypes.

    This keeps the test independent from the libcsound Python package.
    """
    from getcsound import find_csound

    installation = find_csound()
    if installation is None:
        raise RuntimeError("Csound was not found. Run 'risset csound install' first")
    installation.update_environ()

    lib = ctypes.CDLL(str(installation.libpath))
    lib.csoundCreate.restype = ctypes.c_void_p
    lib.csoundCreate.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.csoundCompileCSD.restype = ctypes.c_int
    lib.csoundCompileCSD.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                     ctypes.c_int, ctypes.c_int]
    lib.csoundStart.restype = ctypes.c_int
    lib.csoundStart.argtypes = [ctypes.c_void_p]
    lib.csoundPerformKsmps.restype = ctypes.c_int
    lib.csoundPerformKsmps.argtypes = [ctypes.c_void_p]
    lib.csoundDestroy.restype = None
    lib.csoundDestroy.argtypes = [ctypes.c_void_p]
    return lib


def render_lfnoise() -> int:
    """
    Render test/lfnoise.csd through the Csound C API.

    ``lfnoise`` is an opcode provided by the ``else`` plugin, so a successful
    rendering from within this same process proves that csound can actually
    use the plugin installed above. The realtime output option of the example
    is replaced by a file output so that no audio device is needed.
    """
    try:
        lib = _load_csound()
    except (OSError, RuntimeError) as e:
        print(f"ERROR: could not load Csound: {e}", file=sys.stderr)
        return 1

    csdpath = Path(__file__).parent / "lfnoise.csd"
    csd = csdpath.read_text()

    with tempfile.TemporaryDirectory() as tmpdir:
        outpath = Path(tmpdir) / "lfnoise.wav"
        csd = re.sub(r"<CsOptions>.*?</CsOptions>",
                     f"<CsOptions>\n-o{outpath.as_posix()}\n-d\n-m0\n</CsOptions>",
                     csd, flags=re.DOTALL)

        cs = lib.csoundCreate(None, None)
        if not cs:
            print("ERROR: could not create a Csound instance", file=sys.stderr)
            return 1
        try:
            err = lib.csoundCompileCSD(cs, csd.encode("utf-8"), 1, 1)
            if err != 0:
                print(f"ERROR: could not compile lfnoise.csd (error code {err})",
                      file=sys.stderr)
                return 1
            if lib.csoundStart(cs) != 0:
                print("ERROR: could not start Csound", file=sys.stderr)
                return 1
            while not lib.csoundPerformKsmps(cs):
                pass
        finally:
            lib.csoundDestroy(cs)

        if not outpath.exists() or outpath.stat().st_size == 0:
            print("ERROR: rendering lfnoise.csd produced no output", file=sys.stderr)
            return 1
        print(f"OK: rendered lfnoise.csd ({outpath.stat().st_size} bytes)")

    return 0


def main() -> int:
    idx = risset.MainIndex(update=True)

    plugin = idx.plugins.get('else')
    if plugin is None:
        print("ERROR: plugin 'else' not found in the index", file=sys.stderr)
        return 1

    # 3.2 - 'else' must not be installed at this point
    if idx.is_plugin_installed(plugin):
        print("ERROR: plugin 'else' is already installed before the test", file=sys.stderr)
        return 1
    print("OK: plugin 'else' is not installed")

    # 3.3 - install 'else'
    err = idx.install_plugin(plugin)
    if err is not None:
        print(f"ERROR: could not install plugin 'else': {err}", file=sys.stderr)
        return 1
    print("OK: plugin 'else' installed")

    # 3.4 - the same process must now see it as installed
    if not idx.is_plugin_installed(plugin):
        binary = plugin.find_binary()
        expected_binary = binary.binary_filename() if binary else '<no matching binary>'
        installed_path = idx.plugin_installed_path(plugin)
        print(f"ERROR: plugin 'else' was installed but its binary was not found; "
              f"expected binary {expected_binary!r}, installed path "
              f"{str(installed_path) if installed_path else '<not found>'!r}, "
              f"plugins directory {str(idx.user_plugins_path)!r}.",
              file=sys.stderr)
        return 1
    print("OK: plugin 'else' is installed in the same process")

    # 3.5 - 'lfnoise' must be provided by 'else' for the render test to be meaningful
    if 'lfnoise' not in plugin.opcodes:
        print("ERROR: plugin 'else' does not provide the 'lfnoise' opcode", file=sys.stderr)
        return 1

    # 3.6 - render a csd which uses 'lfnoise' through the Csound API
    if render_lfnoise() != 0:
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
