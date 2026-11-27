#!/usr/bin/env python3
"""
Tests for plugin selection and listing

These are pure-python tests: no csound installation or network access is
required.
"""

import contextlib
import io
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


def _make_plugin(name: str, version: str = "2.0.0", has_binary: bool = True) -> risset.Plugin:
    plugin = risset.Plugin(
        name=name,
        url="",
        version=version,
        short_description=f"The {name} plugin",
        binaries=[],
        opcodes=[],
        author="",
        email="",
        cloned_path=Path("/tmp"),
    )
    binary = object() if has_binary else None
    plugin.find_binary = lambda *args, **kwargs: binary  # type: ignore[method-assign]
    plugin.available_binaries = lambda: [] if has_binary else ["linux-x86_64"]  # type: ignore[method-assign]
    return plugin


def _make_index(plugins, installed=()) -> risset.MainIndex:
    index = object.__new__(risset.MainIndex)
    index.plugins = {plugin.name: plugin for plugin in plugins}
    infos = {name: risset.InstalledPluginInfo(name=name, dllpath=Path(f"/tmp/{name}.so"),
                                              versionstr=installed[name])
             for name in installed}
    index.installed_plugin_info = lambda plugin: infos.get(plugin.name)  # type: ignore[method-assign]
    return index


def _names(selection) -> list[str]:
    return [plugin.name for plugin, _info, _binary in selection]


def test_select_plugins() -> int:
    errors = 0
    with tempfile.TemporaryDirectory():
        p1 = _make_plugin("have")
        p2 = _make_plugin("nobin1", has_binary=False)
        p3 = _make_plugin("nobin2", has_binary=False)
        index = _make_index([p1, p2, p3])

        errors += check(_names(index._select_plugins()) == ["have", "nobin1", "nobin2"],
                        "without filters all plugins should be selected")
        errors += check(_names(index._select_plugins(require_binary=True)) == ["have"],
                        "only plugins with a binary should be selected")
    return errors


def test_select_upgradeable() -> int:
    errors = 0
    p_upgrade = _make_plugin("upgrade", version="2.0.0")
    p_same = _make_plugin("same", version="1.0.0")
    p_newer = _make_plugin("newer", version="1.0.0")
    p_notinstalled = _make_plugin("notinstalled", version="1.0.0")
    index = _make_index([p_upgrade, p_same, p_newer, p_notinstalled],
                        installed={"upgrade": "1.0.0", "same": "1.0.0", "newer": "2.0.0"})

    errors += check(_names(index._select_plugins(upgradeable_only=True)) == ["upgrade"],
                    "upgradeable should only include installed plugins with an older version")
    return errors


def test_list_all_does_not_drop_plugins() -> int:
    errors = 0
    p1 = _make_plugin("nobin1", has_binary=False)
    p2 = _make_plugin("nobin2", has_binary=False)
    index = _make_index([p1, p2])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        index.list_plugins(available=False, oneline=True, header=False)
    out = buf.getvalue()
    errors += check("nobin1" in out and "nobin2" in out,
                    "list_plugins(available=False) should list every unavailable plugin")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        index.list_plugins(available=True, oneline=True, header=False)
    out = buf.getvalue()
    errors += check("nobin1" not in out and "nobin2" not in out,
                    "list_plugins(available=True) should skip plugins without a binary")
    return errors


def test_list_plugins_as_dict() -> int:
    errors = 0
    p1 = _make_plugin("have", version="2.0.0")
    p2 = _make_plugin("nobin", version="1.0.0", has_binary=False)
    index = _make_index([p1, p2], installed={"have": "1.0.0"})

    d = index.list_plugins_as_dict()
    errors += check(set(d) == {"have"}, "default listing should only include available plugins")
    errors += check(d["have"]["installed"] is True, "installed plugin should be marked as installed")

    d = index.list_plugins_as_dict(all=True)
    errors += check(set(d) == {"have", "nobin"}, "all=True should include unavailable plugins")
    errors += check(d["nobin"]["installed"] is False and d["nobin"]["available"] is False,
                    "unavailable plugin should be marked as not installed/available")

    d = index.list_plugins_as_dict(installed=True, all=True)
    errors += check(set(d) == {"have"}, "installed=True should only include installed plugins")
    return errors


def main() -> int:
    old_platform = risset._session.platformid
    old_version = risset._session._csound_version_tuple
    risset._session.platformid = "linux-x86_64"
    risset._session._csound_version_tuple = (7, 0)
    try:
        errors = (test_select_plugins() + test_select_upgradeable()
                  + test_list_all_does_not_drop_plugins() + test_list_plugins_as_dict())
    finally:
        risset._session.platformid = old_platform
        risset._session._csound_version_tuple = old_version
    if errors:
        print(f"{errors} test(s) failed", file=sys.stderr)
        return 1
    print("OK: plugin selection/listing tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
