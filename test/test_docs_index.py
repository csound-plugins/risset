#!/usr/bin/env python3
"""
Tests for the documentation index generation.

These are pure-python tests: no csound installation, network access or
mkdocs installation is required.
"""

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import risset


def check(condition: bool, message: str) -> int:
    if not condition:
        print(f"ERROR: {message}", file=sys.stderr)
        return 1
    return 0


MANPAGE = """# {opcode}

## Syntax

```
kres {opcode} karg
```

## Description

## Abstract

{abstract}

## Examples

```
instr 1
endin
```
"""


def _make_plugin(root: Path, name: str = "demo",
                 short_description: str = "A demo plugin.",
                 long_description: str = "A longer description of the plugin.") -> risset.Plugin:
    docfolder = root / "doc"
    docfolder.mkdir(parents=True)
    (root / "risset.json").write_text("{}", encoding="utf-8")
    for opcode, abstract in [("foo", "Does foo things."), ("bar", "Does bar things.")]:
        (docfolder / f"{opcode}.md").write_text(
            MANPAGE.format(opcode=opcode, abstract=abstract), encoding="utf-8")
    return risset.Plugin(
        name=name,
        url="",
        version="1.0.0",
        short_description=short_description,
        long_description=long_description,
        binaries=[],
        opcodes=["foo", "bar"],
        author="",
        email="",
        cloned_path=root,
    )


def test_split_index() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plugin = _make_plugin(root)
        index = SimpleNamespace(plugins={plugin.name: plugin})
        dest = root / "docs"
        dest.mkdir()

        risset._docs_generate_index(index, dest / "index.md", splitindex=True)
        general = (dest / "index.md").read_text(encoding="utf-8")
        pluginindex = (dest / "index-demo.md").read_text(encoding="utf-8")

        errors += check("* [demo](#demo)" in general,
                        "general index should link to the plugin section")
        errors += check("## [demo](index-demo.md)" in general,
                        "the plugin heading should link to the plugin index")
        errors += check("\n# [demo](index-demo.md)" not in general,
                        "plugin sections should use a second-level heading")
        errors += check("A demo plugin." in general, "general index should show the short description")
        errors += check("A longer description of the plugin." in general,
                        "general index should show the long description")
        errors += check("[bar](opcodes/bar.md), [foo](opcodes/foo.md)" in general,
                        "general index should list the opcodes comma-separated and sorted")
        errors += check("opcodes/foo.md): Does foo things." not in general,
                        "general index should not list opcode abstracts")

        errors += check(pluginindex.startswith("# [demo](index.md)\n"),
                        "plugin index title should link back to the main index")
        errors += check("A demo plugin." in pluginindex, "plugin index should contain the short description")
        errors += check("A longer description of the plugin." in pluginindex,
                        "plugin index should contain the long description")
        errors += check("[bar](opcodes/bar.md), [foo](opcodes/foo.md)" in pluginindex,
                        "plugin index should list the opcodes comma-separated")
    return errors


def test_split_index_multiple_plugins() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        alpha = _make_plugin(base / "alpha-root", name="alpha", short_description="First plugin.")
        beta = _make_plugin(base / "beta-root", name="beta", short_description="Second plugin.")
        index = SimpleNamespace(plugins={plugin.name: plugin for plugin in (beta, alpha)})
        dest = base / "docs"
        dest.mkdir()

        risset._docs_generate_index(index, dest / "index.md", splitindex=True)
        general = (dest / "index.md").read_text(encoding="utf-8")

        errors += check("* [alpha](#alpha)\n* [beta](#beta)" in general,
                        "plugins should be listed as anchors, sorted by name")
        errors += check("## [alpha](index-alpha.md)" in general,
                        "each plugin heading should link to its index page")
        errors += check("## [beta](index-beta.md)" in general,
                        "each plugin heading should link to its index page")
        errors += check((dest / "index-alpha.md").exists() and (dest / "index-beta.md").exists(),
                        "one index page should be written per plugin")
    return errors


def test_combined_index() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plugin = _make_plugin(root)
        index = SimpleNamespace(plugins={plugin.name: plugin})
        dest = root / "docs"
        dest.mkdir()

        risset._docs_generate_index(index, dest / "index.md", splitindex=False)
        general = (dest / "index.md").read_text(encoding="utf-8")

        errors += check("  * [bar](opcodes/bar.md): Does bar things." in general,
                        "combined index should list the opcodes")
        errors += check("index-demo.md" not in general,
                        "combined index should not link to a plugin index")
        errors += check(not (dest / "index-demo.md").exists(),
                        "combined index should not create plugin index files")
    return errors


def main() -> int:
    errors = test_split_index() + test_split_index_multiple_plugins() + test_combined_index()
    if errors:
        print(f"{errors} test(s) failed", file=sys.stderr)
        return 1
    print("OK: documentation index tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
