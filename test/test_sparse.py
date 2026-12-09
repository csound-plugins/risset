#!/usr/bin/env python3
"""
Tests for partial and sparse git checkouts.

These tests create a local git repository and clone from it, so no network
access or csound installation is needed.
"""

import json
import subprocess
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


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _make_repo(root: Path, name: str = "repo") -> Path:
    repo = root / name
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    manifest = {
        "name": "foo",
        "version": "1.0.0",
        "opcodes": ["foo"],
        "short_description": "A test plugin",
        "author": "Test",
        "email": "test@example.com",
        "binaries": [
            {"platform": "linux-x86_64", "url": "https://example.com/libfoo.so",
             "csound_version": ">=7.0"},
        ],
        "assets": [{"extractpath": "assets/*"}],
    }
    files = {
        "risset.json": '{"name": "root"}\n',
        "rootdoc/index.md": "root docs\n",
        "src/foo/risset.json": json.dumps(manifest),
        "src/foo/doc/foo.md": "# foo\n",
        "src/foo/doc/assets/image.png": "image\n",
        "src/foo/assets/a.dat": "a\n",
        "src/foo/assets/sub/b.dat": "b\n",
        "src/foo/examples/foo.csd": "<CsoundSynthesizer/>\n",
        "src/foo/examples/large.flac": "not downloaded\n",
        "other/big.bin": "not downloaded either\n",
    }
    for relpath, contents in files.items():
        path = repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "initial", cwd=repo)
    return repo


def _sparse_patterns() -> list[str]:
    return [
        "risset.json",
        "rootdoc/",
        "src/foo/risset.json",
        "src/foo/doc/",
        "src/foo/assets/*",
        "src/foo/examples/",
    ]


def test_sparse_clone() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = _make_repo(root)
        dest = root / "clone"
        risset._git_clone_into(repo.resolve().as_uri(), dest, depth=1,
                               sparse_paths=_sparse_patterns())
        errors += check((dest / "risset.json").exists(),
                        "root manifest should be checked out")
        errors += check((dest / "rootdoc/index.md").exists(),
                        "root documentation should be checked out")
        errors += check((dest / "src/foo/risset.json").exists(),
                        "plugin manifest should be checked out")
        errors += check((dest / "src/foo/doc/foo.md").exists(),
                        "documentation should be checked out")
        errors += check((dest / "src/foo/doc/assets/image.png").exists(),
                        "documentation assets should be checked out")
        errors += check((dest / "src/foo/assets/sub/b.dat").exists(),
                        "asset glob should be checked out recursively")
        errors += check((dest / "src/foo/examples/foo.csd").exists(),
                        "CSD examples should be checked out")
        errors += check((dest / "src/foo/examples/large.flac").exists(),
                        "example media should be checked out")
        errors += check(not (dest / "other").exists(),
                        "unrelated directories should not be checked out")
    return errors


def test_convert_full_clone() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = _make_repo(root)
        dest = root / "full"
        risset._git_clone_into(repo.resolve().as_uri(), dest, depth=1)
        errors += check((dest / "src/foo/examples/large.flac").exists(),
                        "a full clone should start with all files")

        risset._git_make_sparse(dest, _sparse_patterns())
        errors += check((dest / "src/foo/doc/foo.md").exists(),
                        "conversion should keep needed documentation")
        errors += check((dest / "src/foo/assets/a.dat").exists(),
                        "conversion should keep needed assets")
        errors += check((dest / "src/foo/examples/large.flac").exists(),
                        "conversion should keep the complete examples folder")
        errors += check(not (dest / "other").exists(),
                        "conversion should remove unrelated directories")

        # Paths can be added later, e.g. a local plugin binary or an asset.
        risset._git_sparse_add(dest, ["other/big.bin"])
        errors += check((dest / "other/big.bin").exists(),
                        "adding a sparse path later should check it out")
    return errors


def test_sparse_patterns() -> int:
    errors = 0
    errors += check(risset._manifest_sparse_pattern("") == "risset.json",
                    "empty plugin path should point to the root manifest")
    errors += check(risset._manifest_sparse_pattern("src/foo") == "src/foo/risset.json",
                    "plugin directory should point to its risset.json")
    errors += check(risset._manifest_sparse_pattern("src/foo/custom.json") == "src/foo/custom.json",
                    "an explicit json path should be kept")

    patterns = risset._asset_sparse_patterns(["assets/*"], "src/foo")
    errors += check(patterns == ["src/foo/assets/*"],
                    f"asset glob should be anchored at the plugin folder, got {patterns}")

    try:
        risset._sparse_pattern("../outside")
        errors += check(False, "a sparse path escaping the repository should be rejected")
    except ValueError:
        pass

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plugin = risset.Plugin(
            name="foo",
            url="https://example.com/foo.git",
            version="1.0.0",
            short_description="",
            binaries=[],
            opcodes=[],
            author="",
            email="",
            cloned_path=root,
            manifest_relative_path="src/foo",
            assets=[risset.Asset(source=str(root / "src/foo"),
                                 patterns=["assets/*"])],
        )
        pluginpatterns = risset._plugin_sparse_patterns(plugin)
        errors += check("src/foo/doc/" in pluginpatterns,
                        "plugin patterns should include the doc folder")
        errors += check("src/foo/examples/" in pluginpatterns,
                        "plugin patterns should include the examples folder")
        errors += check("src/foo/assets/*" in pluginpatterns,
                        "plugin patterns should include manifest assets")

        rootplugin = risset.Plugin(
            name="root",
            url="https://example.com/root.git",
            version="1.0.0",
            short_description="",
            binaries=[],
            opcodes=[],
            author="",
            email="",
            cloned_path=root,
            manifest_relative_path="",
        )
        rootpatterns = risset._plugin_sparse_patterns(rootplugin)
        errors += check("doc/" in rootpatterns,
                        "a root plugin should include its root doc folder")
        errors += check("examples/" in rootpatterns,
                        "a root plugin should include its root examples folder")
    return errors


def test_main_index_sparse_checkout() -> int:
    errors = 0
    oldclones = risset.RISSET_CLONES_PATH
    oldrepos = dict(risset._session.cloned_repos)
    oldisgiturl = risset._is_git_url
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root, name="plugins.git")
            data = root / "data"
            data.mkdir()
            _git("init", "-q", cwd=data)
            index = {
                "version": "1.0.0",
                "plugins": {
                    "foo": {"url": repo.resolve().as_uri(), "path": "src/foo"},
                },
            }
            (data / "rissetindex.json").write_text(json.dumps(index), encoding="utf-8")

            risset.RISSET_CLONES_PATH = root / "clones"
            risset._session.cloned_repos.clear()
            # file:// urls are valid git urls but have no netloc, so bypass the
            # url check for this local-only test.
            risset._is_git_url = lambda url: True

            indexobj = risset.MainIndex(data_repo=data, major_version=7)
            plugin = indexobj.plugins.get("foo")
            errors += check(plugin is not None,
                            "the plugin should be parsed from a sparse checkout")
            if plugin is not None:
                clone = plugin.cloned_path
                errors += check((clone / "src/foo/risset.json").exists(),
                                "the plugin manifest should be checked out")
                errors += check((clone / "src/foo/doc/foo.md").exists(),
                                "the plugin documentation should be checked out")
                errors += check((clone / "src/foo/doc/assets/image.png").exists(),
                                "documentation assets should be checked out")
                errors += check((clone / "src/foo/assets/sub/b.dat").exists(),
                                "plugin assets should be checked out")
                errors += check((clone / "src/foo/examples/foo.csd").exists(),
                                "CSD examples should be checked out")
                errors += check((clone / "src/foo/examples/large.flac").exists(),
                                "example media should be checked out")
                errors += check(not (clone / "other").exists(),
                                "unrelated repository content should not be checked out")
                errors += check(indexobj.find_manpage("foo") is not None,
                                "the manpage should be found in the sparse checkout")
    finally:
        risset.RISSET_CLONES_PATH = oldclones
        risset._session.cloned_repos.clear()
        risset._session.cloned_repos.update(oldrepos)
        risset._is_git_url = oldisgiturl
    return errors


def main() -> int:
    errors = (test_sparse_clone() + test_convert_full_clone()
              + test_sparse_patterns() + test_main_index_sparse_checkout())
    if errors:
        print(f"{errors} test(s) failed", file=sys.stderr)
        return 1
    print("OK: sparse checkout tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
