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
                 long_description: str = "A longer description of the plugin.",
                 author: str = "Jane Doe",
                 email: str = "jane@example.com",
                 url: str = "https://example.com/demo",
                 opcodes: tuple[str, ...] = ("foo", "bar")) -> risset.Plugin:
    docfolder = root / "doc"
    docfolder.mkdir(parents=True)
    (root / "risset.json").write_text("{}", encoding="utf-8")
    for opcode in opcodes:
        (docfolder / f"{opcode}.md").write_text(
            MANPAGE.format(opcode=opcode, abstract=f"Does {opcode} things."), encoding="utf-8")
    return risset.Plugin(
        name=name,
        url=url,
        version="1.0.0",
        short_description=short_description,
        long_description=long_description,
        binaries=[],
        opcodes=list(opcodes),
        author=author,
        email=email,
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

        errors += check("* [demo](#demo): A demo plugin." in general,
                        "general index should link to the section and show the abstract")
        errors += check("## [demo](index-demo.md)" in general,
                        "the plugin heading should link to the plugin index")
        errors += check("Author: Jane Doe" in general,
                        "general index should show the plugin's author")
        errors += check("A longer description of the plugin." in general,
                        "general index should show the long description")
        errors += check("bar, foo" in general,
                        "general index should list the opcodes comma-separated and sorted")
        errors += check("[bar](opcodes/bar.md)" not in general,
                        "general index should not link the opcode list")

        errors += check(pluginindex.startswith("# demo\n"),
                        "plugin index should use the plugin name as title")
        errors += check("Author: Jane Doe (jane@example.com)" in pluginindex,
                        "plugin index should show author and email")
        errors += check("URL: https://example.com/demo" in pluginindex,
                        "plugin index should show the plugin url")
        errors += check("A longer description of the plugin." in pluginindex,
                        "plugin index should contain the long description")
        errors += check("| Opcode | Description |" in pluginindex,
                        "plugin index should list opcodes in a table")
        errors += check("| [bar](opcodes/bar.md) | Does bar things. |" in pluginindex,
                        "plugin index should list opcodes sorted, with their abstract")
        errors += check("| [foo](opcodes/foo.md) | Does foo things. |" in pluginindex,
                        "plugin index should list all opcodes")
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

        errors += check("* [alpha](#alpha): First plugin.\n* [beta](#beta): Second plugin." in general,
                        "plugins should be listed with abstracts, sorted by name")
        errors += check("## [alpha](index-alpha.md)" in general,
                        "each plugin heading should link to its index page")
        errors += check("## [beta](index-beta.md)" in general,
                        "each plugin heading should link to its index page")
        errors += check(general.count("---") >= 1, "plugin sections should be separated by a rule")
        errors += check((dest / "index-alpha.md").exists() and (dest / "index-beta.md").exists(),
                        "one index page should be written per plugin")
    return errors


def test_split_index_truncates_opcodes() -> int:
    errors = 0
    opcodes = tuple(f"op{i:02d}" for i in range(1, 26))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plugin = _make_plugin(root, opcodes=opcodes)
        index = SimpleNamespace(plugins={plugin.name: plugin})
        dest = root / "docs"
        dest.mkdir()

        risset._docs_generate_index(index, dest / "index.md", splitindex=True)
        general = (dest / "index.md").read_text(encoding="utf-8")
        pluginindex = (dest / "index-demo.md").read_text(encoding="utf-8")

        expected = ", ".join(opcodes[:20]) + ", ..."
        errors += check(expected in general,
                        "general index should show only the first 20 opcodes and an ellipsis")
        errors += check("op21" not in general,
                        "general index should not list opcodes beyond the limit")
        errors += check("| [op25](opcodes/op25.md) | Does op25 things. |" in pluginindex,
                        "plugin index should list all opcodes")
    return errors


def test_plugin_opcodes_table() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plugin = _make_plugin(root)
        outfile = root / "index-demo.md"
        opcodes = [("bar", "Does bar things."), ("foo", "A | B")]

        risset._docs_generate_plugin_index(plugin, "Long description.", opcodes, outfile)
        text = outfile.read_text(encoding="utf-8")
        errors += check("| Opcode | Description |" in text,
                        "plugin index should have a table header")
        errors += check("| [bar](opcodes/bar.md) | Does bar things. |" in text,
                        "plugin index should have one table row per opcode")
        errors += check("| [foo](opcodes/foo.md) | A \\| B |" in text,
                        "pipes in the abstract should be escaped in table cells")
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


def test_minimal_mkdocs_config() -> int:
    errors = 0
    config = risset._minimal_mkdocs_config()
    errors += check("site_name: Csound Plugins (risset)" in config,
                    "minimal config should use the risset site name")
    errors += check("theme:\n  name: mkdocs" in config,
                    "minimal config should use the default mkdocs theme")
    errors += check("nav:\n  - Home: index.md" in config,
                    "minimal config should only have the index in the navigation")
    errors += check("use_directory_urls: false" in config,
                    "minimal config should keep non-directory urls")
    errors += check("codehilite" in config and "admonition" in config,
                    "minimal config should keep the markdown extensions")
    errors += check("css/minimal.css" in config,
                    "minimal config should load the background override stylesheet")
    errors += check("background: #ffffff" in risset._MINIMAL_MKDOCS_CSS,
                    "the override stylesheet should restore a light body background")
    return errors


def test_packaged_mkdocs_config() -> int:
    errors = 0
    config = risset._mkdocs_config()
    errors += check("site_name: Csound Plugins (risset)" in config,
                    "the packaged config should use the risset site name")
    errors += check("name: readthedocs" in config,
                    "the packaged config should use the readthedocs theme")
    errors += check("css/syntax-highlighting.css" in config,
                    "the packaged config should load the syntax highlighting css")
    return errors


def test_docs_css_overrides() -> int:
    errors = 0
    css = risset._DOCS_CSS_OVERRIDES
    errors += check("text-decoration: none !important" in css,
                    "generated docs should not underline links")
    errors += check("a:hover" in css and "a:visited" in css,
                    "the no-underline rule should cover the link states")
    return errors


def test_packaged_syntax_css() -> int:
    errors = 0
    css = risset._syntax_highlighting_css()
    errors += check("body .k" in css, "the packaged css should contain the pygments token styles")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "docs"
        index = SimpleNamespace(plugins={})
        risset._compile_docs(index, dest, makeindex=False)
        generated = (dest / "css" / "syntax-highlighting.css").read_text(encoding="utf-8")
        errors += check("body .k" in generated,
                        "the generated css should include the packaged token styles")
        errors += check("text-decoration: none !important" in generated,
                        "the generated css should include the no-underline overrides")
    return errors


def main() -> int:
    errors = (test_split_index() + test_split_index_multiple_plugins()
              + test_split_index_truncates_opcodes() + test_plugin_opcodes_table()
              + test_combined_index() + test_minimal_mkdocs_config()
              + test_packaged_mkdocs_config() + test_docs_css_overrides()
              + test_packaged_syntax_css())
    if errors:
        print(f"{errors} test(s) failed", file=sys.stderr)
        return 1
    print("OK: documentation index tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
