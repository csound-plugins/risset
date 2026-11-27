#!/usr/bin/env python3
"""
Tests for extracting complete CSD examples from manpages and the
`risset man --example` command.

These are pure-python tests: no csound installation or network access is
required.
"""

import contextlib
import io
import os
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


MANPAGE = """# demo

## Syntax

```
kres demo karg
```

## Examples

An incomplete snippet:

```csound
kres demo 1
```

A complete example:

```csound
<CsoundSynthesizer>
<CsInstruments>
instr 1
endin
</CsInstruments>
<CsScore>
i 1 0 1
</CsScore>
</CsoundSynthesizer>
```

## See also
"""

EXPECTED = """<CsoundSynthesizer>
<CsInstruments>
instr 1
endin
</CsInstruments>
<CsScore>
i 1 0 1
</CsScore>
</CsoundSynthesizer>
"""


def test_extract_example() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        manpage = Path(tmp) / "demo.md"
        manpage.write_text(MANPAGE, encoding="utf-8")
        example = risset._manpage_csd_example(manpage)
        errors += check(example == EXPECTED, "should extract the first complete CSD example")
    return errors


def test_extract_example_unfenced() -> int:
    errors = 0
    manpage = """# demo

## Examples

```csound
<CsoundSynthesizer>
<CsInstruments>
instr 1
endin
</CsInstruments>
<CsScore>
i 1 0 1
</CsScore>
```
</CsoundSynthesizer>
```
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "demo.md"
        path.write_text(manpage, encoding="utf-8")
        example = risset._manpage_csd_example(path)
        errors += check(example == EXPECTED,
                        "should extract a complete CSD even when the code fence is misplaced")
    return errors


def test_no_example() -> int:
    errors = 0
    manpage = MANPAGE.replace("<CsoundSynthesizer>", "<NotACsd>").replace(
        "</CsoundSynthesizer>", "</NotACsd>")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "demo.md"
        path.write_text(manpage, encoding="utf-8")
        errors += check(risset._manpage_csd_example(path) is None,
                        "should return None when there is no complete CSD example")
    return errors


def test_example_anywhere_in_manpage() -> int:
    errors = 0
    manpage = """# demo

## Description

```csound
<CsoundSynthesizer>
<CsInstruments>
instr 1
endin
</CsInstruments>
<CsScore>
i 1 0 1
</CsScore>
</CsoundSynthesizer>
```
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "demo.md"
        path.write_text(manpage, encoding="utf-8")
        errors += check(risset._manpage_csd_example(path) == EXPECTED,
                        "should find a complete CSD even outside an Examples heading")
    return errors


class _FakeIndex:
    def __init__(self, manpage: Path, opcode: str = "demo"):
        self._manpage = manpage
        self._opcode = opcode

    def defined_opcodes(self):
        return [risset.Opcode(name=self._opcode, plugin="demo")]

    def find_manpage(self, opcode: str, markdown=True):
        return self._manpage


def test_cmd_man_example() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        manpage = Path(tmp) / "demo.md"
        manpage.write_text(MANPAGE, encoding="utf-8")
        index = _FakeIndex(manpage)

        # default: print the example to stdout
        args = SimpleNamespace(opcode=["demo"], html=False, markdown=False, path=False,
                               simplepath=False, example=True, external=False, theme="dark")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            errmsg = risset.cmd_man(index, args)
        errors += check(errmsg == '', f"unexpected error: {errmsg}")
        errors += check(out.getvalue() == EXPECTED + "\n",
                        "the complete CSD example should be written to stdout")

        # --simplepath: save to a temporary .csd and print its path
        args.simplepath = True
        out = io.StringIO()
        csdpath = None
        try:
            with contextlib.redirect_stdout(out):
                errmsg = risset.cmd_man(index, args)
            errors += check(errmsg == '', f"unexpected error: {errmsg}")
            csdpath = Path(out.getvalue().strip())
            errors += check(csdpath.exists(), "the .csd file should exist")
            errors += check(csdpath.suffix == ".csd", "the temporary file should have a .csd suffix")
            errors += check(csdpath.read_text(encoding="utf-8") == EXPECTED,
                            "the .csd file should contain the example")
            errors += check(csdpath.parent != manpage.parent,
                            "the .csd file should not be saved next to the manpage")
        finally:
            if csdpath is not None and csdpath.exists():
                os.remove(csdpath)
    return errors


def test_cmd_man_example_no_csd() -> int:
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        manpage = Path(tmp) / "demo.md"
        manpage.write_text("# demo\n\n## Examples\n\n```csound\nkres demo 1\n```\n",
                           encoding="utf-8")
        index = _FakeIndex(manpage)
        args = SimpleNamespace(opcode=["demo"], html=False, markdown=False, path=False,
                               simplepath=False, example=True, external=False, theme="dark")
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            errmsg = risset.cmd_man(index, args)
        errors += check(errmsg == '', f"unexpected error: {errmsg}")
        errors += check(out.getvalue() == '', "nothing should be printed when no example is found")
        errors += check("No complete CSD example" in err.getvalue(),
                        "an error should mention that no complete example was found")
    return errors


def main() -> int:
    errors = (test_extract_example() + test_extract_example_unfenced()
              + test_no_example() + test_example_anywhere_in_manpage()
              + test_cmd_man_example() + test_cmd_man_example_no_csd())
    if errors:
        print(f"{errors} test(s) failed", file=sys.stderr)
        return 1
    print("OK: man --example tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
